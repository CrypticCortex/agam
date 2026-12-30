"""Local recall measurements. Persist hashes, event IDs and outcomes only."""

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


_SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
 scope TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
 event TEXT NOT NULL, outcome TEXT CHECK(outcome IN ('used','ignored')),
 UNIQUE(scope,session,turn,event)
);
CREATE INDEX IF NOT EXISTS by_session ON receipts(scope,session,event);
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


def feedback(root, *, agent, session_id, event_ids, outcome):
    """An explicit citation or rating applies only to the most recent matching receipt."""
    if outcome not in ("used", "ignored") or not session_id or not event_ids:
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
            """UPDATE receipts SET outcome=? WHERE rowid=(
               SELECT rowid FROM receipts WHERE scope=? AND session=? AND event=?
               ORDER BY rowid DESC LIMIT 1)""",
            ((outcome, scopes[source], session_key, event) for event, source in sources.items()),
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
        feedback(root, agent=agent, session_id=session_id, event_ids=ids, outcome="used")


def metrics(root, *, agent, cwd):
    policy = store.load_policy(root)
    if not policy or agent not in policy["agents"]:
        return {"status": "denied"}
    project, _ = _project(policy, agent, store.canonical_cwd(root, policy, cwd), "")
    scope = _scope(policy, agent, project)
    if not scope:
        return {"status": "denied"}
    with closing(_open(root, agent)) as db:
        total, used, ignored = db.execute(
            """SELECT COUNT(*), COUNT(CASE WHEN outcome='used' THEN 1 END),
                      COUNT(CASE WHEN outcome='ignored' THEN 1 END)
               FROM receipts WHERE scope=?""", (scope,),
        ).fetchone()
        items = db.execute(
            """SELECT event, COUNT(*) AS shown, COUNT(CASE WHEN outcome='used' THEN 1 END) AS used,
                      COUNT(CASE WHEN outcome='ignored' THEN 1 END) AS ignored
               FROM receipts WHERE scope=? GROUP BY event ORDER BY used DESC, shown DESC, event LIMIT 20""",
            (scope,),
        ).fetchall()
    if store.load_policy(root) != policy:
        return {"status": "denied"}
    return {"status": "ok", "injected": total, "used": used, "ignored": ignored,
            "unrated": total - used - ignored,
            "events": [dict(zip(("event_id", "injected", "used", "ignored"), row)) for row in items]}
