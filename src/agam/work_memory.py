"""Index explicit work summaries alongside their quoted conversation evidence."""

from __future__ import annotations

import hashlib
import json
import re


WORK = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_FIELDS = {
    "handoff": ("State", "Next", "Open"),
    "decision": ("Decision",),
    "failure": ("Tried", "Failed because"),
    "resolution": ("Resolves", "Reason"),
    "alias": ("Continues as",),
    "alias-removed": ("No longer continues as",),
}
# Lines a note may add after its required ones, in this order.
_OPTIONAL = {
    "decision": ("Topic", "Evidence", "Based on"),
    "handoff": ("Objective", "Evidence", "Based on"),
    "failure": ("Command", "Entity", "Evidence", "Based on"),
}
_ALIASES = ("alias", "alias-removed")
EVENT_ID = re.compile(r"[0-9a-f]{64}\Z")

# Confirmed quotations are dependent on their cited events, even after a rebuild.
_REVIEW_CITATIONS = re.compile(
    r"\[Agam review [0-9a-f]{64} (?:claude|codex|cursor) (?:user|assistant)((?: [0-9a-f]{64}){1,3})\]\Z"
)


def review_sources(values):
    match = _REVIEW_CITATIONS.search(values.get("Decision", values.get("State", "")))
    return match[1].split() if match else []


WITHDRAWN = "[Agam session withdrawn]"
OBSERVED = "observed:"
IMPORT_REVIEW = "import-review:"
_RESERVED = ("note:", OBSERVED, IMPORT_REVIEW)
# The exact IDs next_turn() makes. Evidence from before the prefix was reserved may hold others.
_NOTE_TURN = re.compile(r"note:(?:initial|[0-9a-f]{64})\Z")

# Views built by an older version lack rows in the tables below; only a rebuild adds them.
RUN_INDEX_VERSION = 2
INDEX_VERSION = 3

# Authorized views and the lazy private write guard use the same replay rules.
SCHEMA = """
CREATE TABLE IF NOT EXISTS work_notes (
 seq INTEGER PRIMARY KEY REFERENCES events(seq),
 source_id TEXT NOT NULL, work TEXT NOT NULL, kind TEXT NOT NULL,
 slot TEXT NOT NULL, current INTEGER NOT NULL, previous TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS current_slot ON work_notes(source_id,slot) WHERE current=1;
CREATE INDEX IF NOT EXISTS current_work ON work_notes(source_id,work,seq DESC) WHERE current=1;
CREATE INDEX IF NOT EXISTS recent_notes ON work_notes(source_id,kind,seq DESC) WHERE current=1;
CREATE TABLE IF NOT EXISTS reviewed_sources (
 origin TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES work_notes(seq), PRIMARY KEY(origin,seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS work_aliases (
 seq INTEGER PRIMARY KEY REFERENCES events(seq),
 source_id TEXT NOT NULL, work TEXT NOT NULL, successor TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alias_successor ON work_aliases(source_id,successor);
CREATE TABLE IF NOT EXISTS session_runs (
 seq INTEGER PRIMARY KEY REFERENCES events(seq),
 source_id TEXT NOT NULL, agent TEXT NOT NULL, session_id TEXT NOT NULL,
 position INTEGER NOT NULL, prompts INTEGER NOT NULL, second_prompt INTEGER NOT NULL, hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_position ON session_runs(source_id,agent,session_id,position);
CREATE INDEX IF NOT EXISTS run_hash ON session_runs(source_id,agent,hash);
"""

# True for event {seq} when an earlier session holds the same run up to it, and the two
# sessions share at least two user turns. One shared opening prompt is not a fork.
COPIED = """EXISTS (SELECT 1 FROM session_runs r
 JOIN session_runs o ON o.source_id=r.source_id AND o.agent=r.agent AND o.hash=r.hash
  AND o.session_id<>r.session_id AND o.seq<r.seq
 JOIN session_runs r2 ON r2.source_id=r.source_id AND r2.agent=r.agent AND r2.session_id=r.session_id AND r2.second_prompt=1
 JOIN session_runs o2 ON o2.source_id=o.source_id AND o2.agent=o.agent AND o2.session_id=o.session_id
  AND o2.second_prompt=1 AND o2.hash=r2.hash
 WHERE r.seq={seq})"""


def reserved_turn(turn_id):
    """Only Agam's own writers may use these turn IDs; a client that sends one is spoofing a note."""
    return turn_id.startswith(_RESERVED)


def format_note(kind, work, values):
    """Generate exactly the same full-message format recognized by the hooks."""
    if not WORK.fullmatch(work) or kind not in _FIELDS:
        raise ValueError("invalid_work_item")
    lines = [f"Work item: {work}"]
    for field in (*_FIELDS[kind], *_OPTIONAL.get(kind, ())):
        value = values.get(field)
        if value is None and field in _OPTIONAL.get(kind, ()):
            continue
        value = value or ("none" if field == "Open" else "")
        limit = 4096 if field == "Evidence" else 1024
        if not value.strip() or len(value.encode()) > limit or len(value.splitlines(keepends=True)) != 1:
            raise ValueError("invalid_note_field")
        if any(ord(c) < 32 for c in value):
            raise ValueError("invalid_note_field")
        if kind in _ALIASES and (not WORK.fullmatch(value) or value.casefold() == work.casefold()):
            raise ValueError("invalid_note_field")
        if field == "Topic" and not WORK.fullmatch(value):
            raise ValueError("invalid_topic")
        if field in ("Resolves", "Based on") and not EVENT_ID.fullmatch(value):
            raise ValueError("invalid_event_id")
        lines.append(f"{field}: {value.strip()}")
    return "\n".join(lines)


def parse(text, *, explicit=False):
    """Return (work, kind, fields) for an exact note.

    Aliases and optional lines count only in an explicit `agam history` note, never in
    an assistant message that happens to have the same shape.
    """
    if len(text) > 8192 or not text.startswith("Work item: "):
        return None
    lines = text.strip().splitlines()
    work = lines[0][len("Work item: "):].strip().casefold()
    if not WORK.fullmatch(work):
        return None
    for kind, required in _FIELDS.items():
        if not explicit and (kind in _ALIASES or kind == "resolution"):
            continue
        values, rest = {}, lines[1:]
        for label in (*required, *(_OPTIONAL.get(kind, ()) if explicit else ())):
            prefix = label + ": "
            if rest and rest[0].startswith(prefix) and rest[0][len(prefix):].strip():
                values[label] = rest.pop(0)[len(prefix):].strip()
            elif label in required:
                break
        else:
            if rest or kind in _ALIASES and not WORK.fullmatch(values[required[0]]):
                continue
            if "Topic" in values and not WORK.fullmatch(values["Topic"]):
                continue
            if any(field in values and not EVENT_ID.fullmatch(values[field]) for field in ("Resolves", "Based on")):
                continue
            return work, kind, values
    return None


def explicit_note(row):
    return bool(_NOTE_TURN.match(row["turn_id"]))


def slot(work, kind, values):
    if kind in _ALIASES:
        # Both kinds share the slot, so a removal closes the alias and the reverse.
        kind, subject = "alias", next(iter(values.values())).casefold()
    elif kind == "decision":
        subject = values.get("Topic", "").casefold()
    else:
        subject = values["Tried"].casefold() if kind == "failure" else ""
    return hashlib.sha256(f"{kind}\0{work}\0{subject}".encode()).hexdigest()


def _extend_run(db, row):
    """Add one message to its session's running hash; a revision keeps its place and rehashes what follows."""
    if reserved_turn(row["turn_id"]):
        return  # A transcript copy never holds notes or observed failures.
    session = (row["source_id"], row["source_agent"], row["session_id"])
    where = "source_id=? AND agent=? AND session_id=?"
    if row["supersedes"]:
        old = db.execute("SELECT r.seq,r.position FROM session_runs r JOIN events e ON e.seq=r.seq WHERE e.event_id=?",
                         (row["supersedes"],)).fetchone()
        if not old:
            return
        db.execute("DELETE FROM session_runs WHERE seq=?", (old[0],))
        if row["text"] == WITHDRAWN:
            return
        position = old[1]
    else:
        position = db.execute(f"SELECT COALESCE(MAX(position),0)+1 FROM session_runs WHERE {where}", session).fetchone()[0]
    db.execute("INSERT INTO session_runs VALUES(?,?,?,?,?,0,0,'')", (row["seq"], *session, position))
    before = db.execute(f"SELECT hash,prompts FROM session_runs WHERE {where} AND position<? ORDER BY position DESC LIMIT 1",
                        (*session, position)).fetchone()
    digest, prompts = before if before else ("", 0)
    tail = db.execute(f"""SELECT seq,role,text FROM session_runs JOIN events USING(seq,source_id,session_id)
                          WHERE {where} AND position>=? ORDER BY position""", (*session, position)).fetchall()
    for seq, role, text in tail:
        prompts += role == "user"
        digest = hashlib.sha256(json.dumps([digest, role, text]).encode()).hexdigest()
        db.execute("UPDATE session_runs SET hash=?,prompts=?,second_prompt=? WHERE seq=?",
                   (digest, prompts, int(role == "user" and prompts == 2), seq))


def _restore_prior(db, row, key, previous):
    # Private catch-up can see future tombstones while replaying the log. The
    # answer must match incremental publication at exactly this event.
    db.execute(
        """UPDATE work_notes SET current=1 WHERE source_id=? AND slot=? AND kind<>'withdrawn-review'
           AND seq=(SELECT e.seq FROM events e WHERE e.event_id=? AND NOT EXISTS(
               SELECT 1 FROM events v WHERE v.message_key=e.message_key AND v.seq>e.seq AND v.seq<=?))""",
        (row["source_id"], key, previous, row["seq"]),
    )


def _release_copied_notes(db, row):
    """The second shared prompt proves a fork: undo the slots its earlier copied messages took."""
    copies = db.execute(
        """SELECT n.seq,n.slot,n.previous FROM work_notes n JOIN session_runs r ON r.seq=n.seq
           WHERE r.source_id=? AND r.agent=? AND r.session_id=? AND r.seq<>? AND n.current=1
           ORDER BY n.seq DESC""",
        (row["source_id"], row["source_agent"], row["session_id"], row["seq"])).fetchall()
    for seq, slot, previous in copies:
        if not db.execute("SELECT " + COPIED.format(seq="?"), (seq,)).fetchone()[0]:
            continue
        db.execute("UPDATE work_notes SET current=0 WHERE seq=?", (seq,))
        _restore_prior(db, row, slot, previous)


def _retire_revision(db, row):
    prior = db.execute(
        """SELECT n.seq, n.kind, n.slot, n.previous FROM work_notes n JOIN events e USING(seq)
           WHERE e.event_id=? AND n.source_id=? AND n.current=1""", (row["supersedes"], row["source_id"]),
    ).fetchone()
    if not prior:
        return
    seq, kind, key, previous = prior
    db.execute("UPDATE work_notes SET current=0 WHERE seq=?", (seq,))
    if row["text"] == WITHDRAWN and kind == "resolution":
        # Undo only this resolution. Never revive a withdrawn or revised warning.
        _restore_prior(db, row, key, previous)


def index_event(db, row, *, complete=True, visible=True):
    """Close the old slot in the same transaction as publishing the new event.

    `complete` is false for a view from an older index version: its runs would lack earlier messages.
    """
    if row["supersedes"]:
        _retire_revision(db, row)
        db.execute(
            """UPDATE work_notes SET current=0,kind='withdrawn-review'
               WHERE source_id=? AND seq IN (SELECT seq FROM reviewed_sources WHERE origin=?)""",
            (row["source_id"], row["supersedes"]),
        )
    if complete:
        _extend_run(db, row)
        if db.execute("SELECT " + COPIED.format(seq="?"), (row["seq"],)).fetchone()[0]:
            if db.execute("SELECT second_prompt FROM session_runs WHERE seq=?", (row["seq"],)).fetchone()[0]:
                _release_copied_notes(db, row)
            return  # A copied summary must not replace a newer one.
    parsed = parse(row["text"], explicit=explicit_note(row)) if row["role"] == "assistant" else None
    if not parsed:
        return
    work, kind, values = parsed
    source = row["source_id"]
    if kind == "resolution":
        target = db.execute(
            """SELECT n.slot FROM work_notes n JOIN events e USING(seq) WHERE n.source_id=?
               AND n.work=? AND n.kind='failure' AND n.current=1 AND e.event_id=?""",
            (source, work, values["Resolves"]),
        ).fetchone()
        if not target:
            return
        key = target[0]
    else:
        key = slot(work, kind, values)
    prior = db.execute(
        """SELECT n.seq, e.event_id FROM work_notes n JOIN events e ON e.seq=n.seq
           WHERE n.source_id=? AND n.slot=? AND n.current=1""", (source, key),
    ).fetchone()
    expected = values.get("Based on")
    if row["turn_id"].startswith(IMPORT_REVIEW) or expected and (not prior or prior[1] != expected):
        if not visible:
            return
        reason = "conflict" if expected else "import-review"
        db.execute(
            "INSERT INTO work_notes(seq,source_id,work,kind,slot,current,previous) VALUES(?,?,?,?,?,0,?)",
            (row["seq"], source, work, reason, key, expected),
        )
        return
    if prior:
        db.execute("UPDATE work_notes SET current=0 WHERE seq=?", (prior[0],))
    if not visible:
        return
    db.execute(
        "INSERT INTO work_notes(seq,source_id,work,kind,slot,current,previous) VALUES(?,?,?,?,?,1,?)",
        (row["seq"], source, work, kind, key, prior[1] if prior else row["supersedes"]),
    )
    if explicit_note(row):
        db.executemany("INSERT INTO reviewed_sources(origin,seq) VALUES(?,?)",
                       ((origin, row["seq"]) for origin in review_sources(values)))
    if kind == "alias":
        db.execute("INSERT INTO work_aliases(seq,source_id,work,successor) VALUES(?,?,?,?)",
                   (row["seq"], source, work, values["Continues as"].casefold()))


def next_turn(db, source, agent, session, redacted):
    """Deduplicate consecutive CLI retries, but allow an intentional A → B → A."""
    latest = db.execute(
        """SELECT event_id,turn_id,source_agent,session_id,text FROM events
           WHERE source_id=? ORDER BY seq DESC LIMIT 1""", (source,),
    ).fetchone()
    if (latest and latest["source_agent"] == agent and latest["session_id"] == session
            and latest["turn_id"].startswith("note:") and latest["text"] == redacted):
        return latest["turn_id"]
    return "note:" + (latest["event_id"] if latest else "initial")
