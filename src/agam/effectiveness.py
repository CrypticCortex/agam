"""Paired trials scoped to one history reader, project and policy."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

from . import conversations as store, recall_receipts
from .continuity import _project


_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_trials (
 scope TEXT NOT NULL, task TEXT NOT NULL, condition TEXT NOT NULL, session TEXT NOT NULL,
 result TEXT NOT NULL, tokens INTEGER, elapsed_ms INTEGER, avoided_repeats INTEGER NOT NULL,
 avoided_retries INTEGER NOT NULL, handoff INTEGER NOT NULL,
 PRIMARY KEY(scope,task,condition)
) WITHOUT ROWID
"""


def _scope(root, agent, cwd):
    policy = store.load_policy(root)
    if not policy or not isinstance(agent, str) or agent not in policy["agents"] or not os.path.isabs(cwd):
        return None, None
    project, _ = _project(policy, agent, store.canonical_cwd(root, policy, str(cwd)), "")
    return policy, recall_receipts._scope(policy, agent, project)


def _count(value):
    return type(value) is int and 0 <= value < 2**53


_MEASURES = {"scenario": "TEXT", "origin": "TEXT", "stale_claims": "INTEGER", "clarifications": "INTEGER",
             "wide_injections": "INTEGER"}
SCENARIOS = ("handoff", "preference", "budget")


def _extended(db):
    return any(row[1] == "scenario" for row in db.execute("PRAGMA table_info(task_trials)"))


def record(root, *, agent, cwd, session_id, task, condition, result, tokens=None, elapsed_ms=None,
           avoided_repeats=0, avoided_retries=0, handoff=False, scenario=None, origin=None,
           stale_claims=None, clarifications=None, wide_injections=None):
    """A task identifies a single pair. Identical retries are safe, corrections need a new task."""
    if (condition not in ("memory", "baseline") or result not in ("passed", "failed", "unknown")
            or any(not isinstance(s, str) or not s.strip() or len(s) > 512 for s in (session_id, task))
            or not all(_count(n) for n in (tokens, elapsed_ms) if n is not None)
            or not _count(avoided_repeats) or not _count(avoided_retries) or type(handoff) is not bool):
        return {"status": "invalid"}
    if any(v is not None for v in (scenario, origin, stale_claims, clarifications, wide_injections)):
        if (wide_injections is not None and (scenario != "budget" or wide_injections not in (0, 1))
                or scenario not in SCENARIOS or origin not in ("model", "fixture") or result == "unknown"
                or not all(_count(v) for v in (stale_claims, clarifications, wide_injections) if v is not None)):
            return {"status": "invalid"}
    policy, scope = _scope(root, agent, cwd)
    if not scope:
        return {"status": "denied"}
    key = scope, store._digest(task), condition
    sample = store._digest(session_id), result, tokens, elapsed_ms, avoided_repeats, avoided_retries, int(handoff)
    try:
        with closing(recall_receipts._open(root, agent)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            extended = _extended(db)
            if scenario and not extended:
                for field, kind in _MEASURES.items():
                    db.execute(f"ALTER TABLE task_trials ADD COLUMN {field} {kind}")
                extended = True
            extra = ""
            if extended:
                existing = db.execute(
                    "SELECT scenario,origin FROM task_trials WHERE scope=? AND task=? LIMIT 1", key[:2],
                ).fetchone()
                if existing and existing != (scenario, origin):
                    return {"status": "conflict"}
                sample += (scenario, origin, stale_claims, clarifications, wide_injections)
                extra = "," + ",".join(_MEASURES)
            columns = "session,result,tokens,elapsed_ms,avoided_repeats,avoided_retries,handoff" + extra
            values = (*key, *sample)
            marks = ",".join("?" for _ in values)
            db.execute(f"INSERT OR IGNORE INTO task_trials(scope,task,condition,{columns}) VALUES({marks})", values)
            saved = db.execute(
                f"SELECT {columns} "
                "FROM task_trials WHERE scope=? AND task=? AND condition=?", key,
            ).fetchone()
            if store.load_policy(root) != policy:
                db.rollback()
                return {"status": "denied"}
            return {"status": "recorded" if saved == sample else "conflict"}
    except (OSError, sqlite3.Error):
        return {"status": "unavailable"}


# A missing result excludes only the pass comparison. Cost samples have
# separate denominators and a real zero must survive the aggregation.
_PAIRS = """
WITH trials AS (SELECT * FROM task_trials WHERE scope=? {selection}), pairs AS (
 SELECT b.result AS baseline, m.result AS memory,
        b.result != 'unknown' AND m.result != 'unknown' AS known,
        m.tokens-b.tokens AS tokens, m.elapsed_ms-b.elapsed_ms AS milliseconds
 {fields}
 FROM trials b JOIN trials m USING(scope,task)
 WHERE b.condition='baseline' AND m.condition='memory'
)
SELECT count(*) AS pairs, count(*) FILTER (WHERE known) AS known_pairs,
 count(*) FILTER (WHERE known AND baseline='passed') AS baseline_passed,
 count(*) FILTER (WHERE known AND memory='passed') AS memory_passed,
 count(*) FILTER (WHERE baseline='failed' AND memory='passed') AS wins,
 count(*) FILTER (WHERE baseline='passed' AND memory='failed') AS regressions,
 count(tokens) AS token_pairs, sum(tokens) AS token_delta,
 count(milliseconds) AS time_pairs, sum(milliseconds) AS elapsed_ms_delta
 {totals}
FROM pairs
"""


def _evaluations(db, scope):
    # Missing cost or malformed responses must never count as zero.
    fields, totals = [], []
    for alias, arm in (("b", "baseline"), ("m", "memory")):
        for metric in ("stale_claims", "clarifications", "wide_injections", "tokens", "elapsed_ms"):
            name = arm + "_" + metric
            fields.append(f", {alias}.{metric} AS {name}")
            totals.append(f", CASE WHEN count({name})=count(*) THEN sum({name}) END AS {name}")
    sql = _PAIRS.format(selection="AND scenario=? AND origin=?", fields=" ".join(fields), totals=" ".join(totals))
    for scenario, origin in db.execute(
        "SELECT DISTINCT scenario,origin FROM task_trials WHERE scope=? AND scenario IS NOT NULL ORDER BY 1,2",
        (scope,),
    ):
        if scenario not in SCENARIOS or origin not in ("fixture", "model"):
            continue
        row = dict(db.execute(sql, (scope, scenario, origin)).fetchone())
        for arm in ("baseline", "memory"):
            row[arm + "_rate"] = row[arm + "_passed"] / row["pairs"] if row["pairs"] else None
        yield dict(scenario=scenario, origin=origin, **row)


def dashboard(root, *, agent, cwd):
    """Read aggregate counts only. Never create or migrate the reader's database."""
    policy, scope = _scope(root, agent, cwd)
    if not scope:
        return {"status": "denied"}
    totals = dict.fromkeys(("pairs", "known_pairs", "unpaired", "baseline_passed", "memory_passed", "wins",
                            "regressions", "token_pairs", "time_pairs", "outdated"), 0)
    totals.update(token_delta=None, elapsed_ms_delta=None)
    for prefix in ("", "baseline_"):
        for name in ("runs", "avoided_repeats", "avoided_retries", "handoffs"):
            totals[prefix + name] = 0
    try:
        path = store._path(root, "receipts", agent + ".sqlite")
        if path.exists():
            with closing(store._connect(path)) as db:
                db.execute("BEGIN")
                totals["outdated"] = db.execute(
                    "SELECT count(*) FROM receipts WHERE scope=? AND rating='outdated'", (scope,),
                ).fetchone()[0]
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_trials'").fetchone():
                    selection = ""
                    if _extended(db):
                        selection = "AND scenario IS NULL"
                        totals["evaluations"] = list(_evaluations(db, scope))
                    sql = _PAIRS.format(selection=selection, fields="", totals="")
                    totals.update(db.execute(sql, (scope,)).fetchone())
                    for arm in db.execute(
                        "SELECT condition,count(*) AS runs,sum(avoided_repeats) AS avoided_repeats,"
                        "sum(avoided_retries) AS avoided_retries,sum(handoff) AS handoffs "
                        f"FROM task_trials WHERE scope=? {selection} GROUP BY condition", (scope,),
                    ):
                        prefix = "baseline_" if arm["condition"] == "baseline" else ""
                        for name in ("runs", "avoided_repeats", "avoided_retries", "handoffs"):
                            totals[prefix + name] = arm[name]
                    totals["unpaired"] = totals["runs"] + totals["baseline_runs"] - 2 * totals["pairs"]
    except (OSError, sqlite3.Error, ValueError):
        return {"status": "unavailable"}
    if store.load_policy(root) != policy:
        return {"status": "denied"}
    return {"status": "ok", **totals}
