"""Count which recalled entities reached an agent and which its reply named.

The file sits beside the graph, not in it, so recall never writes to the graph.
It holds entity names, hashed sessions and times. Losing it loses only counts.
"""

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FILENAME = "recall-receipts.sqlite"
_SCHEMA = """CREATE TABLE IF NOT EXISTS receipts (
    agent TEXT NOT NULL,
    session TEXT NOT NULL,
    entity TEXT NOT NULL,
    shown_at TEXT NOT NULL,
    used_at TEXT,
    UNIQUE(agent, session, entity))"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _session(session_id):
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _open(path, *, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    os.close(os.open(path, flags, 0o600))
    # Recall waits for this, so give up quickly and do not wait for the disk.
    db = sqlite3.connect(str(path), timeout=0.1)
    db.execute("PRAGMA synchronous=OFF")
    return db


def record_shown(path, agent, session_id, names):
    """Keep one row per entity and session, however often it is repeated."""
    with closing(_open(path, create=True)) as db, db:
        db.execute(_SCHEMA)
        db.executemany(
            "INSERT OR IGNORE INTO receipts(agent,session,entity,shown_at) VALUES(?,?,?,?)",
            [(agent, _session(session_id), name, _now()) for name in names],
        )


def mark_used(path, agent, session_id, reply):
    """Mark entities whose exact name the reply contains as a whole word."""
    if not os.path.exists(path):
        return
    with closing(_open(path)) as db, db:
        session = _session(session_id)
        shown = db.execute(
            "SELECT entity FROM receipts WHERE agent=? AND session=? AND used_at IS NULL",
            (agent, session),
        ).fetchall()
        db.executemany(
            "UPDATE receipts SET used_at=? WHERE agent=? AND session=? AND entity=?",
            [(_now(), agent, session, name) for (name,) in shown
             if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", reply)],
        )


def counts(path):
    """Return ({agent: (sessions, shown, used)}, {entity: (shown, used)}) without writing."""
    if not os.path.exists(path):
        return {}, {}
    with closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True)) as db:
        agents = db.execute(
            "SELECT agent,COUNT(DISTINCT session),COUNT(*),COUNT(used_at) FROM receipts GROUP BY agent"
        ).fetchall()
        entities = db.execute(
            """SELECT entity,COUNT(*),COUNT(used_at) FROM receipts
               GROUP BY entity ORDER BY COUNT(*) DESC, entity"""
        ).fetchall()
    return {row[0]: row[1:] for row in agents}, {row[0]: row[1:] for row in entities}
