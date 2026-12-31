"""Manual paired trials scoped to one history reader, project and policy."""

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


def record(root, *, agent, cwd, session_id, task, condition, result, tokens=None, elapsed_ms=None,
           avoided_repeats=0, avoided_retries=0, handoff=False):
    """A task identifies a single pair. Identical retries are safe, corrections need a new task."""
    if (condition not in ("memory", "baseline") or result not in ("passed", "failed", "unknown")
            or any(not isinstance(s, str) or not s.strip() or len(s) > 512 for s in (session_id, task))
            or not all(_count(n) for n in (tokens, elapsed_ms) if n is not None)
            or not _count(avoided_repeats) or not _count(avoided_retries) or type(handoff) is not bool):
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
            db.execute("INSERT OR IGNORE INTO task_trials VALUES(?,?,?,?,?,?,?,?,?,?)", (*key, *sample))
            saved = db.execute(
                "SELECT session,result,tokens,elapsed_ms,avoided_repeats,avoided_retries,handoff "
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
WITH pairs AS (
 SELECT b.result AS baseline, m.result AS memory,
        b.result != 'unknown' AND m.result != 'unknown' AS known,
        m.tokens-b.tokens AS tokens, m.elapsed_ms-b.elapsed_ms AS milliseconds
 FROM task_trials b JOIN task_trials m USING(scope,task)
 WHERE b.scope=? AND b.condition='baseline' AND m.condition='memory'
)
SELECT count(*) AS pairs, count(*) FILTER (WHERE known) AS known_pairs,
 count(*) FILTER (WHERE known AND baseline='passed') AS baseline_passed,
 count(*) FILTER (WHERE known AND memory='passed') AS memory_passed,
 count(*) FILTER (WHERE baseline='failed' AND memory='passed') AS wins,
 count(*) FILTER (WHERE baseline='passed' AND memory='failed') AS regressions,
 count(tokens) AS token_pairs, sum(tokens) AS token_delta,
 count(milliseconds) AS time_pairs, sum(milliseconds) AS elapsed_ms_delta
FROM pairs
"""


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
                    totals.update(db.execute(_PAIRS, (scope,)).fetchone())
                    for arm in db.execute(
                        "SELECT condition,count(*) AS runs,sum(avoided_repeats) AS avoided_repeats,"
                        "sum(avoided_retries) AS avoided_retries,sum(handoff) AS handoffs "
                        "FROM task_trials WHERE scope=? GROUP BY condition", (scope,),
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
