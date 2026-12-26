"""Index explicit work summaries alongside their quoted conversation evidence."""

from __future__ import annotations

import hashlib
import re


WORK = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_FIELDS = {
    "handoff": ("State", "Next", "Open"),
    "decision": ("Decision",),
    "failure": ("Tried", "Failed because"),
}

# Only the authorized view needs this index. Never duplicate message bodies.
SCHEMA = """
CREATE TABLE IF NOT EXISTS work_notes (
 seq INTEGER PRIMARY KEY REFERENCES events(seq),
 source_id TEXT NOT NULL, work TEXT NOT NULL, kind TEXT NOT NULL,
 slot TEXT NOT NULL, current INTEGER NOT NULL, previous TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS current_slot ON work_notes(source_id,slot) WHERE current=1;
CREATE INDEX IF NOT EXISTS current_work ON work_notes(source_id,work,seq DESC) WHERE current=1;
CREATE INDEX IF NOT EXISTS recent_notes ON work_notes(source_id,kind,seq DESC) WHERE current=1;
"""


def format_note(kind, work, values):
    """Generate exactly the same full-message format recognized by the hooks."""
    if not WORK.fullmatch(work) or kind not in _FIELDS:
        raise ValueError("invalid_work_item")
    lines = [f"Work item: {work}"]
    for field in _FIELDS[kind]:
        value = values.get(field) or ("none" if field == "Open" else "")
        if not value.strip() or len(value.encode()) > 1024 or len(value.splitlines(keepends=True)) != 1:
            raise ValueError("invalid_note_field")
        if any(ord(c) < 32 for c in value):
            raise ValueError("invalid_note_field")
        lines.append(f"{field}: {value.strip()}")
    return "\n".join(lines)


def _parse(text):
    if len(text) > 4096 or not text.startswith("Work item: "):
        return None
    lines = text.strip().splitlines()
    work = lines[0][len("Work item: "):].strip().casefold()
    if not WORK.fullmatch(work):
        return None
    for kind, fields in _FIELDS.items():
        if len(lines) != len(fields) + 1:
            continue
        values = []
        for label, line in zip(fields, lines[1:]):
            prefix = label + ": "
            if not line.startswith(prefix) or not line[len(prefix):].strip():
                break
            values.append(line[len(prefix):].strip())
        else:
            subject = values[0].casefold() if kind == "failure" else ""
            slot = hashlib.sha256(f"{kind}\0{work}\0{subject}".encode()).hexdigest()
            return work, kind, slot
    return None


def index_event(db, row):
    """Close the old slot in the same transaction as publishing the new event."""
    if row["supersedes"]:
        db.execute("UPDATE work_notes SET current=0 WHERE seq=(SELECT seq FROM events WHERE event_id=?)",
                   (row["supersedes"],))
    parsed = _parse(row["text"]) if row["role"] == "assistant" else None
    if not parsed:
        return
    work, kind, slot = parsed
    source = row["source_id"]
    prior = db.execute(
        """SELECT n.seq, e.event_id FROM work_notes n JOIN events e ON e.seq=n.seq
           WHERE n.source_id=? AND n.slot=? AND n.current=1""", (source, slot),
    ).fetchone()
    if prior:
        db.execute("UPDATE work_notes SET current=0 WHERE seq=?", (prior[0],))
    db.execute(
        "INSERT INTO work_notes(seq,source_id,work,kind,slot,current,previous) VALUES(?,?,?,?,?,1,?)",
        (row["seq"], source, work, kind, slot, prior[1] if prior else row["supersedes"]),
    )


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
