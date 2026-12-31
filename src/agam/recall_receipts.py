"""Local recall measurements. No prompt bodies. Optional rating reasons are redacted on write and read."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing

if __package__:
    from . import conversations as store, history_view
    from .continuity import _project
else:
    import conversations as store
    import history_view
    from continuity import _project


RATINGS = ("used", "ignored", "helpful", "wrong", "outdated", "irrelevant", "misleading")
RESULTS = ("passed", "failed", "unknown")

# Preserve the old outcome column. Earlier clients used it for both ratings and citations.
_FIELDS = {"cited": "INTEGER NOT NULL DEFAULT 0", "rating": "TEXT", "reason": "TEXT", "result": "TEXT"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
 scope TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
 event TEXT NOT NULL, outcome TEXT CHECK(outcome IN ('used','ignored')),
 UNIQUE(scope,session,turn,event)
);
CREATE INDEX IF NOT EXISTS by_session ON receipts(scope,session,event);
CREATE TABLE IF NOT EXISTS file_hints (
 key TEXT PRIMARY KEY, state TEXT NOT NULL, revision INTEGER NOT NULL
);
"""
_CITATION = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def _scope(policy, agent, source):
    if not policy or agent not in store.AGENTS:
        return None
    config = policy["agents"].get(agent)
    if not config or not config["recall"]:
        return None
    profile = policy["profiles"][config["profile"]]
    if agent not in profile["readers"] or source not in profile["sources"]:
        return None
    return store._digest([policy, agent, source])


def _open(root, agent):
    path = store._path(root, "receipts", agent + ".sqlite", create=True)
    db = sqlite3.connect(str(path), timeout=0.1)
    try:
        os.chmod(path, 0o600)
        db.executescript(_SCHEMA)
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            with db:
                db.execute("BEGIN IMMEDIATE")
                existing = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
                for name, kind in _FIELDS.items():
                    if name not in existing:
                        db.execute(f"ALTER TABLE receipts ADD COLUMN {name} {kind}")
                db.execute("PRAGMA user_version=1")
        return db
    except Exception:
        db.close()
        raise


def record(root, policy, agent, project, session, turn, events):
    """Only record complete evidence lines that fit in the returned packet."""
    scope = _scope(policy, agent, project)
    if not scope or not events or not isinstance(session, str) or not session or not turn:
        return
    session_key, turn_key = store._digest(session), store._digest(turn)
    with closing(_open(root, agent)) as db, db:
        db.executemany("INSERT OR IGNORE INTO receipts(scope, session, turn, event) VALUES(?,?,?,?)",
                       ((scope, session_key, turn_key, event) for event in events))


def file_transition(root, policy, agent, project, session, event, checkout, state):
    """Count a repeat only after the file changed state in this particular checkout."""
    scope = _scope(policy, agent, project)
    if not scope or not session:
        return False
    session_key = store._digest(session)
    key = store._digest([scope, session_key, event, str(checkout)])
    with closing(_open(root, agent)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT state,revision FROM file_hints WHERE key=?", (key,)).fetchone()
        if previous and previous[0] == state:
            return False
        revision = previous[1] + 1 if previous else 1
        db.execute("INSERT OR REPLACE INTO file_hints VALUES(?,?,?)", (key, state, revision))
        db.execute("INSERT INTO receipts(scope,session,turn,event) VALUES(?,?,?,?)",
                   (scope, session_key, store._digest(["file", key, revision]), event))
        return True


def first_shown(root, policy, agent, project, session, events, *, limit):
    """Record advice once per session, and return the events that this call is the first to show."""
    scope = _scope(policy, agent, project)
    if not scope or not events:
        return []
    # A list never has the digest of a client's turn string.
    session_key, turn_key, shown = store._digest(session), store._digest(["advice"]), []
    with closing(_open(root, agent)) as db, db:
        for event in events:
            if len(shown) < limit and db.execute(
                    "INSERT OR IGNORE INTO receipts(scope, session, turn, event) VALUES(?,?,?,?)",
                    (scope, session_key, turn_key, event)).rowcount:
                shown.append(event)
    return shown


def feedback(root, *, agent, session_id, event_ids, outcome, reason=""):
    """An explicit citation or rating applies only to the most recent matching receipt."""
    if not session_id or not event_ids or not isinstance(reason, str):
        return {"status": "invalid"}
    if outcome == "cited":
        update, values = "cited=1", ()
    elif outcome in RESULTS:
        update, values = "result=?", (outcome,)
    elif outcome in RATINGS:
        if len(reason.encode()) > 1024 or any(ord(c) < 32 for c in reason):
            return {"status": "invalid"}
        update, values = "rating=?, reason=?", (outcome, store.redact(reason) or None)
    else:
        return {"status": "invalid"}
    policy = store.load_policy(root)
    if not policy or agent not in policy["agents"]:
        return {"status": "denied"}
    # A prompt can explicitly select project B while the reader works in A.
    # Resolve each event through the current authorized view, never from cwd.
    try:
        with history_view.reader(root, agent, policy) as view:
            sources = view.cited_sources(event_ids)
    except (ValueError, OSError, sqlite3.Error):
        return {"status": "denied"}
    if not sources:
        return {"status": "no_receipt"}
    session_key = store._digest(session_id)
    scopes = {source: _scope(policy, agent, source) for source in set(sources.values())}
    with closing(_open(root, agent)) as db, db:
        db.executemany(
            f"""UPDATE receipts SET {update} WHERE rowid=(
               SELECT rowid FROM receipts WHERE scope=? AND session=? AND event=?
               ORDER BY rowid DESC LIMIT 1)""",
            ((*values, scopes[source], session_key, event) for event, source in sources.items()),
        )
        if store.load_policy(root) != policy:
            db.rollback()
            return {"status": "denied"}
        return {"status": "recorded" if db.total_changes else "no_receipt"}


def record_citations(root, *, agent, session_id, text):
    if not isinstance(text, str):
        return
    ids = set(_CITATION.findall(text[:65536]))
    if ids:
        feedback(root, agent=agent, session_id=session_id, event_ids=ids, outcome="cited")


def metrics(root, *, agent, cwd):
    policy = store.load_policy(root)
    if not policy or agent not in policy["agents"]:
        return {"status": "denied"}
    project, _ = _project(policy, agent, store.canonical_cwd(root, policy, cwd), "")
    scope = _scope(policy, agent, project)
    if not scope:
        return {"status": "denied"}
    # "used" is the backward-compatible union. A citation never sets the explicit rating.
    expressions = {
        "injected": "COUNT(*)",
        "used": "COUNT(CASE WHEN cited OR outcome='used' OR rating IN ('used','helpful') THEN 1 END)",
        "ignored": "COUNT(CASE WHEN COALESCE(rating,outcome)='ignored' THEN 1 END)",
        "unrated": "COUNT(CASE WHEN rating IS NULL AND outcome IS NULL THEN 1 END)",
        "cited": "COUNT(CASE WHEN cited THEN 1 END)",
        "legacy": "COUNT(outcome)",
        "explicit_used": "COUNT(CASE WHEN rating='used' THEN 1 END)",
        "unknown": "COUNT(CASE WHEN result IS NULL OR result='unknown' THEN 1 END)",
    }
    for rating in RATINGS:
        if rating not in expressions:
            expressions[rating] = f"COUNT(CASE WHEN rating='{rating}' THEN 1 END)"
    for result in ("passed", "failed"):
        expressions[result] = f"COUNT(CASE WHEN result='{result}' THEN 1 END)"
    columns = ", ".join(f"{sql} AS {name}" for name, sql in expressions.items())
    with closing(_open(root, agent)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        totals = dict(db.execute(f"SELECT {columns} FROM receipts WHERE scope=?", (scope,)).fetchone())
        items = [dict(row) for row in db.execute(
            f"SELECT event AS event_id, {columns} FROM receipts WHERE scope=? "
            "GROUP BY event ORDER BY injected DESC, event LIMIT 20", (scope,))]
        reasons = db.execute("SELECT event, rating, reason FROM receipts WHERE scope=? AND reason IS NOT NULL "
                             "ORDER BY rowid DESC LIMIT 20", (scope,)).fetchall()
    if store.load_policy(root) != policy:
        return {"status": "denied"}
    try:
        with history_view.reader(root, agent, policy) as view:
            visible = view.cited_sources([r["event_id"] for r in items] + [r["event"] for r in reasons])
    except (OSError, ValueError, TypeError, sqlite3.Error):
        visible = {}
    return {"status": "ok", **totals,
            "events": [r for r in items if visible.get(r["event_id"]) == project],
            "reasons": [{"event_id": eid, "rating": rating, "reason": store.redact(reason)}
                        for eid, rating, reason in reasons if visible.get(eid) == project]}
