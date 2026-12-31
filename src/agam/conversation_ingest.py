"""Explicit, bounded transcript recovery with transactional checkpoints."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

from . import conversations as store, work_memory


MAX_IMPORT_BYTES = 32 * 1024 * 1024


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(item["text"] for item in value if isinstance(item, dict)
                         and item.get("type") in ("text", "input_text", "output_text")
                         and isinstance(item.get("text"), str))
    return ""


_COMMAND_ECHOES = ("<command-name>", "<command-message>", "<local-command-stdout>", "<local-command-caveat>")


def _continues_turn(event):
    """Claude user records written for the current turn, never typed: compaction summaries and interrupt markers."""
    message = event.get("message")
    text = _text(message.get("content")) if isinstance(message, dict) else ""
    return bool(event.get("isCompactSummary")) or text.lstrip().startswith("[Request interrupted by user")


def _command_echo(event):
    message = event.get("message")
    text = _text(message.get("content")) if isinstance(message, dict) else ""
    return text.lstrip().startswith(_COMMAND_ECHOES)


def _visible(event, agent, offset):
    if not isinstance(event, dict):
        raise ValueError("unsupported_record")
    if event.get("isSidechain") or event.get("isMeta"):
        return None
    if agent == "codex":
        payload = event.get("payload", {})
        if event.get("type") == "session_meta" and isinstance(payload.get("source"), dict):
            raise ValueError("internal_session")
        if event.get("type") != "event_msg" or payload.get("type") not in ("user_message", "agent_message"):
            if "type" not in event:
                raise ValueError("unsupported_record")
            return None
        role = "user" if payload["type"] == "user_message" else "assistant"
        if payload.get("phase") not in (None, "final_answer"):
            return None
        text = _text(payload.get("message"))
        native = payload.get("turn_id") or event.get("turn_id")
    elif agent == "claude":
        role = event.get("type")
        if role not in ("user", "assistant"):
            if "type" not in event:
                raise ValueError("unsupported_record")
            return None
        message = event.get("message", {})
        if not isinstance(message, dict):
            raise ValueError("unsupported_record")
        if role == "user" and (_continues_turn(event) or _command_echo(event)):
            return None
        text = _text(message.get("content"))
        native = event.get("prompt_id") or event.get("promptId")
    else:
        role = event.get("role")
        if role not in ("user", "assistant"):
            if "type" not in event:
                raise ValueError("unsupported_record")
            return None
        message = event.get("message", {})
        if not isinstance(message, dict):
            raise ValueError("unsupported_record")
        text = _text(message.get("content"))
        native = event.get("generation_id")
    if not text.strip():
        return None
    identifier = native or "transcript:" + str(event.get("uuid") or event.get("id") or offset)
    return dict(role=role, text=text, turn_id=identifier, native=bool(native))


def ingest_file(root, *, agent, session_id, cwd, path, transcript_root):
    policy = store.load_policy(root)
    if not isinstance(agent, str) or agent not in store.AGENTS or policy is None or not policy["agents"].get(agent, {}).get("capture"):
        return {"status": "disabled", "imported": 0}
    source = store._source(policy, agent, store.canonical_cwd(root, policy, cwd))
    if source is None:
        return {"status": "denied", "imported": 0}
    try:
        base = Path(os.path.abspath(transcript_root))
        relative = Path(os.path.abspath(path)).relative_to(base)
        path = store._path(base, *relative.parts)
    except (OSError, ValueError, TypeError):
        return {"status": "denied", "imported": 0}
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {"status": "incomplete", "reason": "source_unreadable", "imported": 0}
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_IMPORT_BYTES:
            return {"status": "incomplete", "reason": "source_too_large_or_not_regular", "imported": 0}
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            raw = handle.read(MAX_IMPORT_BYTES + 1)
        after = os.fstat(descriptor)
        if len(raw) > MAX_IMPORT_BYTES or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return {"status": "incomplete", "reason": "source_changed_during_read", "imported": 0}
    finally:
        os.close(descriptor)
    connection = store._connect(store._path(root, "private", "evidence.sqlite", create=True), write=True)
    key = "ingest:" + store._digest([agent, session_id, source, str(path)])
    imported, status = 0, "captured"
    try:
        connection.executescript(work_memory.SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        checkpoint = json.loads(store._meta(connection, key, '{}'))
        offset = checkpoint.get("offset", 0)
        counts = checkpoint.get("counts", {"user": 0, "assistant": 0})
        if offset > len(raw) or checkpoint.get("digest", hashlib.sha256(b"").hexdigest()) != hashlib.sha256(raw[:offset]).hexdigest():
            return {"status": "source_changed", "imported": 0}
        start_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        before_import = connection.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        # Claude assistant records carry no prompt id: they belong to the turn of the
        # latest user record. The live hook keeps one assistant message per turn (the
        # final one), so only the last assistant text of a turn in this read is stored;
        # a later read that finds a newer one supersedes it as a revision.
        turn, parsed, final = checkpoint.get("turn"), [], {}
        position = offset
        for line in raw[offset:].splitlines(keepends=True):
            if not line.endswith(b"\n"):
                status = "incomplete"
                break
            try:
                event = json.loads(line)
                message = _visible(event, agent, position)
                # A slash-command echo is a submitted prompt, so it starts its turn
                # (unverified against a real transcript); summaries and interrupts do not.
                if agent == "claude" and event.get("type") == "user" and not (event.get("isSidechain") or event.get("isMeta") or _continues_turn(event)):
                    turn = event.get("prompt_id") or event.get("promptId")
                    turn = turn if isinstance(turn, str) and turn else None
            except (ValueError, TypeError, UnicodeError, AttributeError):
                status = "incomplete"
                break
            if message and agent == "claude" and message["role"] == "assistant" and not message["native"] and turn:
                message.update(turn_id=turn, native=True)
                final[turn] = len(parsed)
            parsed.append((line, message, turn))
            position += len(line)
        for index, (line, message, turn) in enumerate(parsed):
            if message and message["role"] == "assistant" and final.get(message["turn_id"], index) != index:
                message = None
            if message:
                native = message.pop("native")
                role = message["role"]
                if work_memory.reserved_turn(str(message["turn_id"])):
                    status = "incomplete"
                    break
                if not native:
                    existing = connection.execute(
                        "SELECT e.turn_id,e.text FROM events e WHERE e.source_id=? AND e.source_agent=? AND e.session_id=? AND e.role=? "
                        # Notes and observed failures are not transcript messages, so they take no place in the count.
                        "AND e.turn_id NOT GLOB 'note:*' AND e.turn_id NOT GLOB 'observed:*' "
                        "AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.message_key=e.message_key AND newer.seq>e.seq) ORDER BY e.seq LIMIT 1 OFFSET ?",
                        (source, agent, session_id, role, counts[role]),
                    ).fetchone()
                    if existing:
                        # Re-apply the current rules to the stored side: this only helps when the
                        # current rules redact MORE than the rules the row was stored under. Rows
                        # stored under rules that redacted differently or less, or rows the current
                        # import filters out, still need manual reconciliation.
                        redacted = store.redact(message["text"])
                        if existing["text"] != redacted and store.redact(existing["text"]) != redacted:
                            status = "reconciliation_required"
                            break
                        message["turn_id"] = existing["turn_id"]
                try:
                    store._record(connection, source=source, agent=agent, session_id=session_id,
                                  before_import=before_import, **message)
                except ValueError as error:
                    status = "reconciliation_required" if str(error) == "reconciliation_required" else "incomplete"
                    break
                counts[role] += 1
            offset += len(line)
            checkpoint["turn"] = turn
        if store.load_policy(root) != policy:
            raise ValueError("continuity_policy_changed")
        store._set_meta(connection, key, json.dumps({"offset": offset, "digest": hashlib.sha256(raw[:offset]).hexdigest(), "counts": counts, "turn": checkpoint.get("turn"), "source_ref": str(path)}))
        imported = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] - start_count
        through = connection.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        connection.commit()
    finally:
        connection.close()
    result = {"status": status, "imported": imported, "captured_through": through, "source_offset": offset}
    try:
        progress = store.publish_pending(root)
        profile = policy["agents"][agent]["profile"]
        if status == "captured" and source in policy["profiles"][profile]["sources"] and progress.get(profile, 0) >= through:
            result.update(status="ready", published_through=progress[profile])
    except (OSError, ValueError, sqlite3.Error):
        result["reason"] = "publication_pending"
    return result
