"""Which session stated each graph fact, and what happens when one is withdrawn.

These tables are separate from graph-schema.sql: existing graphs never re-run
that file, and published Codex stores are built from it and must not receive
session IDs. Every writer calls ``ensure_tables`` in its own transaction.
"""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

if __package__:
    from .graph_fts import index_entity
else:
    from graph_fts import index_entity

PRE_TRACKING = "pre-tracking"
WITHDRAWN_REASON = "source-withdrawn"
# Placeholders the hooks use when a client sends no session ID. Many sessions
# share them, so they can never identify one source.
_NO_SESSION = {"", "unknown", "cursor-unknown"}
_STATUS_KEYS = ("status", "obsoleted-at", "obsolete-reason")
_TABLES = (
    """CREATE TABLE IF NOT EXISTS fact_sources (
        entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        withdrawn_at TEXT,
        UNIQUE(entity_id, agent, session_id))""",
    "CREATE INDEX IF NOT EXISTS idx_fact_sources_session ON fact_sources(agent, session_id)",
    """CREATE TABLE IF NOT EXISTS relationship_sources (
        relationship_id INTEGER NOT NULL REFERENCES relationships(id) ON DELETE CASCADE,
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        withdrawn_at TEXT,
        PRIMARY KEY(relationship_id, agent, session_id))""",
    "CREATE INDEX IF NOT EXISTS idx_relationship_sources_session ON relationship_sources(agent, session_id)",
    """CREATE TABLE IF NOT EXISTS withdrawal_effects (
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
        effect TEXT NOT NULL CHECK(effect IN ('closed', 'restored', 'retained')),
        PRIMARY KEY(agent, session_id, entity_id))""",
    """CREATE TABLE IF NOT EXISTS fact_wordings (
        seq INTEGER PRIMARY KEY,
        entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        description TEXT NOT NULL,
        attribution TEXT,
        severity TEXT,
        UNIQUE(entity_id, agent, session_id))""",
    """CREATE TABLE IF NOT EXISTS proposal_closures (
        entity_id INTEGER PRIMARY KEY REFERENCES entities(id) ON DELETE CASCADE,
        closed_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS withdrawn_sessions (
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        withdrawn_at TEXT NOT NULL,
        UNIQUE(agent, session_id))""",
    """CREATE TABLE IF NOT EXISTS markdown_sources (
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        file TEXT NOT NULL,
        title TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE(agent, session_id, file, title))""",
)


def _now():
    return datetime.now(timezone.utc).isoformat()


def known_source(agent, session_id):
    """Return (agent, session), or None when they cannot identify one session."""
    if not isinstance(agent, str) or not isinstance(session_id, str):
        return None
    if agent in ("", "unknown", PRE_TRACKING) or session_id in _NO_SESSION:
        return None
    return agent, session_id


def has_table(db, name):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def ensure_tables(db):
    # executescript would commit the caller's transaction.
    for statement in _TABLES:
        db.execute(statement)


def is_withdrawn(db, source):
    return bool(source and has_table(db, "withdrawn_sessions") and db.execute(
        "SELECT 1 FROM withdrawn_sessions WHERE agent=? AND session_id=?", source
    ).fetchone())


def _metadata(db, entity_id):
    return dict(db.execute(
        "SELECT key,value FROM properties WHERE entity_id=? AND key IN ('source-agent','severity')",
        (entity_id,),
    ))


def _remember(db, entity_id, source, description, attribution, severity):
    # REPLACE allocates a new sequence even for two writes in the same second.
    db.execute(
        """INSERT OR REPLACE INTO fact_wordings
           (entity_id,agent,session_id,description,attribution,severity) VALUES(?,?,?,?,?,?)""",
        (entity_id, *source, description, attribution, severity),
    )


def record_source(db, entity_id, source, *, existed, previous=None, description=None, severity=None):
    """Link a fact to its session in the caller's transaction.

    A fact that predates tracking, or that an unidentified writer states, gets a
    permanent ``pre-tracking`` row, so withdrawing one session cannot close it.
    """
    ensure_tables(db)
    stamp = _now()
    tracked = db.execute(
        "SELECT 1 FROM fact_sources WHERE entity_id=? LIMIT 1", (entity_id,)
    ).fetchone()
    rows = [source] if source else [(PRE_TRACKING, "")]
    if source and existed and not tracked:
        rows.append((PRE_TRACKING, ""))
    db.executemany(
        """INSERT OR IGNORE INTO fact_sources(entity_id,agent,session_id,recorded_at)
           VALUES(?,?,?,?)""",
        [(entity_id, *row, stamp) for row in rows],
    )
    if description is not None:
        # Preserve manual/imported text before the first tracked change.
        if source and previous is not None and db.execute(
            """SELECT 1 FROM fact_sources WHERE entity_id=? AND agent=?
               AND NOT EXISTS (SELECT 1 FROM fact_wordings WHERE entity_id=?)""",
            (entity_id, PRE_TRACKING, entity_id),
        ).fetchone():
            tags = _metadata(db, entity_id)
            _remember(db, entity_id, (PRE_TRACKING, ""), previous, tags.get("source-agent"), tags.get("severity"))
        _remember(db, entity_id, source or (PRE_TRACKING, ""), description, source[0] if source else None, severity)
    # A path-only sighting supports the name, never a withdrawn description.
    if source and existed and (description or not previous):
        _reopen(db, entity_id)


def record_untracked(db, names):
    """Mark a batch of facts whose writer has no session, without reopening any."""
    ensure_tables(db)
    stamp = _now()
    names = list(names)
    db.executemany(
        """INSERT OR IGNORE INTO fact_sources(entity_id,agent,session_id,recorded_at)
           SELECT id,?,'',? FROM entities WHERE name=?""",
        ((PRE_TRACKING, stamp, name) for name in names),
    )

    # An explicit import supersedes earlier agent wording. Snapshot only
    # previously tracked facts so bulk imports need no second copy of the graph.
    db.executemany(
        """INSERT OR REPLACE INTO fact_wordings
           (entity_id,agent,session_id,description,attribution,severity)
           SELECT id,?,'',coalesce(description,''),
                  (SELECT value FROM properties WHERE entity_id=e.id AND key='source-agent'),
                  (SELECT value FROM properties WHERE entity_id=e.id AND key='severity')
           FROM entities e WHERE name=?
           AND EXISTS (SELECT 1 FROM fact_wordings WHERE entity_id=e.id)""",
        ((PRE_TRACKING, name) for name in names),
    )


def observe_relationship(db, name, relation, target_id, source):
    """Capture one observation in the same transaction as its target entity."""
    origin = db.execute("SELECT id FROM entities WHERE name=?", (name,)).fetchone()
    if not origin:
        return
    stamp = _now()
    edge = (origin[0], target_id, relation)
    inserted = db.execute(
        """INSERT INTO relationships(source_id,target_id,relation,weight,created)
           VALUES(?,?,?,0.7,?) ON CONFLICT(source_id,target_id,relation) DO NOTHING""",
        (*edge, stamp),
    )
    add = """INSERT OR IGNORE INTO relationship_sources(relationship_id,agent,session_id,recorded_at)
             VALUES(?,?,?,?)"""
    if inserted.rowcount:
        edge_id = inserted.lastrowid
    else:
        edge_id, = db.execute(
            "SELECT id FROM relationships WHERE source_id=? AND target_id=? AND relation=?", edge
        ).fetchone()
        if not db.execute("SELECT 1 FROM relationship_sources WHERE relationship_id=?", (edge_id,)).fetchone():
            db.execute(add, (edge_id, PRE_TRACKING, "", stamp))
    db.execute(add, (edge_id, *(source or (PRE_TRACKING, "")), stamp))


def record_manual_relationships(db, edges):
    """An operator can confirm an existing observed edge by importing or relating it."""
    if not has_table(db, "relationship_sources") or not db.execute(
        "SELECT 1 FROM relationship_sources LIMIT 1"
    ).fetchone():
        return  # Bulk loads into a fresh or pre-tracking graph have no observations to confirm.
    stamp = _now()
    db.executemany(
        """INSERT OR IGNORE INTO relationship_sources(relationship_id,agent,session_id,recorded_at)
           SELECT r.id,?,'',? FROM relationships r
           JOIN entities s ON s.id=r.source_id JOIN entities t ON t.id=r.target_id
           WHERE s.name=? AND t.name=? AND r.relation=?
           AND EXISTS (SELECT 1 FROM relationship_sources WHERE relationship_id=r.id)""",
        ((PRE_TRACKING, stamp, *edge) for edge in edges),
    )


def relationships_for_review(db, source=None):
    """Operator-only candidates whose endpoints still exist but all edge support is gone."""
    if not has_table(db, "relationship_sources") or not has_table(db, "relationships"):
        return []
    where = "AND f.agent=? AND f.session_id=?" if source else ""
    return [
        {"source": name, "relation": relation, "target": target}
        for name, relation, target in db.execute(
            f"""SELECT DISTINCT s.name,r.relation,t.name FROM relationship_sources f
                JOIN relationships r ON r.id=f.relationship_id
                JOIN entities s ON s.id=r.source_id JOIN entities t ON t.id=r.target_id
                WHERE f.withdrawn_at IS NOT NULL {where}
                AND NOT EXISTS (SELECT 1 FROM relationship_sources live
                                WHERE live.relationship_id=r.id AND live.withdrawn_at IS NULL)
                AND NOT EXISTS (SELECT 1 FROM properties p WHERE p.entity_id IN (s.id,t.id)
                                AND p.key='status' AND p.value='obsolete')
                ORDER BY s.name,r.relation,t.name""", source or (),
        )
    ]


def _reopen(db, entity_id):
    """Match the exact automatic closure. Operator commands change the timestamp."""
    closed = db.execute(
        """SELECT 1 FROM properties status
           JOIN properties closed ON closed.entity_id=status.entity_id
                AND closed.key='obsoleted-at' AND closed.value=status.updated
           WHERE status.entity_id=? AND status.key='status' AND status.value='obsolete'
             AND (EXISTS (SELECT 1 FROM proposal_closures p WHERE p.entity_id=status.entity_id
                          AND p.closed_at=closed.value)
                  OR EXISTS (SELECT 1 FROM fact_sources f WHERE f.entity_id=status.entity_id
                             AND f.withdrawn_at=closed.value))""",
        (entity_id,),
    ).fetchone()
    if closed:
        db.execute("DELETE FROM proposal_closures WHERE entity_id=?", (entity_id,))
        db.executemany(
            "DELETE FROM properties WHERE entity_id=? AND key=?",
            [(entity_id, key) for key in _STATUS_KEYS],
        )


def merge_sources(db, source_id, target_id):
    """Keep both facts' evidence when two entities become one."""
    ensure_tables(db)
    tracked = {row[0] for row in db.execute(
        "SELECT DISTINCT entity_id FROM fact_sources WHERE entity_id IN (?,?)",
        (source_id, target_id),
    )}
    if len(tracked) == 1:
        record_source(db, target_id, None, existed=True)
    db.execute(
        "UPDATE OR IGNORE fact_wordings SET entity_id=? WHERE entity_id=?",
        (target_id, source_id),
    )
    db.execute(
        "UPDATE OR IGNORE fact_sources SET entity_id=? WHERE entity_id=?",
        (target_id, source_id),
    )
    db.execute(
        "UPDATE OR IGNORE withdrawal_effects SET entity_id=? WHERE entity_id=?",
        (target_id, source_id),
    )
    # Merge moves the non-conflicting edges in place. The ones left on the old
    # entity will be cascade-deleted, so move their support to the surviving edge.
    duplicates = db.execute(
        """SELECT old.id,kept.id FROM relationships old JOIN relationships kept
           ON kept.relation=old.relation
           AND kept.source_id=CASE old.source_id WHEN ? THEN ? ELSE old.source_id END
           AND kept.target_id=CASE old.target_id WHEN ? THEN ? ELSE old.target_id END
           WHERE old.source_id=? OR old.target_id=?""",
        (source_id, target_id, source_id, target_id, source_id, source_id),
    ).fetchall()
    for old, kept in duplicates:
        tracked = db.execute(
            "SELECT COUNT(DISTINCT relationship_id) FROM relationship_sources WHERE relationship_id IN (?,?)",
            (old, kept),
        ).fetchone()[0]
        if tracked == 1:
            db.execute(
                """INSERT OR IGNORE INTO relationship_sources(relationship_id,agent,session_id,recorded_at)
                   VALUES(?,?,'',?)""", (kept, PRE_TRACKING, _now()),
            )
        db.execute(
            "UPDATE OR IGNORE relationship_sources SET relationship_id=? WHERE relationship_id=?",
            (kept, old),
        )


def claim_markdown(path, source, entries):
    """Record (file, title) pairs before the files change, in a commit of its own.

    A crash can then list a title that was never written, but cannot hide one
    that was. Return the new pairs, or None when the session is withdrawn.
    """
    with closing(sqlite3.connect(str(path), timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if is_withdrawn(db, source):
            return None
        ensure_tables(db)
        stamp = _now()
        return [entry for entry in dict.fromkeys(entries) if db.execute(
            """INSERT OR IGNORE INTO markdown_sources(agent,session_id,file,title,recorded_at)
               VALUES(?,?,?,?,?)""", (*source, *entry, stamp)
        ).rowcount]


def release_markdown(db, source, entries):
    """Drop claims for entries that were not written."""
    db.executemany(
        "DELETE FROM markdown_sources WHERE agent=? AND session_id=? AND file=? AND title=?",
        [(*source, *entry) for entry in entries],
    )


def _restore_wording(db, entity_id, source, stamp):
    """If this session supplied the current text, restore the latest active statement."""
    latest = db.execute(
        """SELECT agent,session_id,description,attribution,severity FROM fact_wordings w
           JOIN fact_sources f USING(entity_id,agent,session_id)
           WHERE entity_id=? AND (f.withdrawn_at IS NULL OR (agent=? AND session_id=?))
           ORDER BY seq DESC LIMIT 1""", (entity_id, *source),
    ).fetchone()
    if not latest or latest[:2] != source:
        return
    old = db.execute(
        "SELECT id,name,type,description FROM entities WHERE id=?", (entity_id,)
    ).fetchone()
    if old[3] != latest[2]:
        return  # Preserve a later edit made outside the tracked writers.
    remaining = db.execute(
        """SELECT w.attribution,w.description,w.severity FROM fact_wordings w
           JOIN fact_sources f USING(entity_id,agent,session_id)
           WHERE w.entity_id=? AND f.withdrawn_at IS NULL ORDER BY w.seq DESC LIMIT 1""",
        (entity_id,),
    ).fetchone()
    # Legacy evidence can establish the name without retaining any wording.
    attribution, description, severity = remaining or (None, "", None)
    if description != old[3]:
        db.execute("UPDATE entities SET description=?,updated=? WHERE id=?", (description, stamp, entity_id))
        index_entity(db, (*old[:3], description), old=old)
    current = _metadata(db, entity_id)
    for key, prior, value in (("source-agent", latest[3], attribution), ("severity", latest[4], severity)):
        if current.get(key) != prior:
            continue  # Leave later manual metadata edits intact.
        if value is None:
            db.execute("DELETE FROM properties WHERE entity_id=? AND key=?", (entity_id, key))
        else:
            db.execute(
                """INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)
                   ON CONFLICT(entity_id,key) DO UPDATE SET value=excluded.value,updated=excluded.updated""",
                (entity_id, key, value, stamp),
            )
    return description != old[3]


def withdraw(path, agent, session_id):
    """Close facts that only this session supports. Safe to repeat."""
    source = known_source(agent, session_id)
    if source is None:
        return {"status": "invalid", "closed": []}
    with closing(sqlite3.connect(str(path), timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        ensure_tables(db)
        stamp = _now()
        db.execute("INSERT OR IGNORE INTO withdrawn_sessions VALUES(?,?,?)", (*source, stamp))
        affected = db.execute(
            """SELECT e.id,e.name FROM fact_sources f JOIN entities e ON e.id=f.entity_id
               WHERE f.agent=? AND f.session_id=? AND f.withdrawn_at IS NULL ORDER BY e.name""",
            source,
        ).fetchall() if has_table(db, "entities") else []
        db.execute(
            """UPDATE fact_sources SET withdrawn_at=?
               WHERE agent=? AND session_id=? AND withdrawn_at IS NULL""", (stamp, *source))
        db.execute(
            """UPDATE relationship_sources SET withdrawn_at=?
               WHERE agent=? AND session_id=? AND withdrawn_at IS NULL""", (stamp, *source))
        effects = {entity_id: "retained" for entity_id, _ in affected}
        closed = []
        for entity_id, name in affected:
            if db.execute(
                "SELECT 1 FROM fact_sources WHERE entity_id=? AND withdrawn_at IS NULL", (entity_id,)
            ).fetchone():
                if _restore_wording(db, entity_id, source, stamp):
                    effects[entity_id] = "restored"
                continue
            if db.execute(
                "SELECT 1 FROM properties WHERE entity_id=? AND key='status' AND value='obsolete'",
                (entity_id,),
            ).fetchone():
                continue
            db.executemany(
                """INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)
                   ON CONFLICT(entity_id,key) DO UPDATE SET
                   value=excluded.value, updated=excluded.updated""",
                [(entity_id, key, value, stamp) for key, value in
                 zip(_STATUS_KEYS, ("obsolete", stamp, WITHDRAWN_REASON))],
            )
            closed.append(name)
            effects[entity_id] = "closed"
        db.executemany(
            "INSERT INTO withdrawal_effects(agent,session_id,entity_id,effect) VALUES(?,?,?,?)",
            ((*source, entity_id, effect) for entity_id, effect in effects.items()),
        )
        markdown = [{"file": file, "title": title} for file, title in db.execute(
            """SELECT file,title FROM markdown_sources WHERE agent=? AND session_id=?
               ORDER BY file,title""", source)]
    return {"status": "withdrawn", "closed": closed,
            "kept": len(affected) - len(closed), "markdown": markdown}
