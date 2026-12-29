#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Show relevant lessons before commands or edits. The post hook shares this index."""

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

CACHE_MAX_AGE = 3600
SEVERITY = {"high": 0, "medium": 1, "low": 2}


def _cache_fresh(db, cache):
    try:
        cached = cache.stat().st_mtime
        newest = db.stat().st_mtime
        wal = Path(f"{db}-wal")
        if wal.exists():
            newest = max(newest, wal.stat().st_mtime)
        return newest < cached and 0 <= time.time() - cached < CACHE_MAX_AGE
    except OSError:
        return False


def _load_trigger_index(cache):
    db = Path(os.environ.get("AGAM_KG_PATH", Path.home() / ".agam/knowledge/graph.db"))
    index = {"tool": [], "error": [], "file": []}
    if _cache_fresh(db, cache):
        try:
            cached = json.loads(cache.read_text())
            if isinstance(cached, dict) and index.keys() <= cached.keys():
                return cached
        except (ValueError, OSError):
            pass

    if not db.is_file():
        return index
    try:
        with closing(sqlite3.connect(db, timeout=2)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            rows = conn.execute("""
                SELECT e.name, e.description, p.key, p.value
                FROM entities e
                JOIN properties p ON e.id = p.entity_id
                WHERE e.type = 'lesson'
                  AND NOT EXISTS (SELECT 1 FROM properties s WHERE s.entity_id=e.id
                                  AND s.key='status' AND s.value='obsolete')
                  AND p.key IN (
                      'trigger-tool', 'trigger-error', 'trigger-file', 'severity', 'reminder'
                  )
            """).fetchall()
    except sqlite3.Error:
        return index

    lessons = {}
    for name, desc, key, value in rows:
        lesson = lessons.setdefault(name, {"desc": desc, "severity": "medium", "reminder": ""})
        if key in ("severity", "reminder"):
            lesson[key] = value
            continue
        triggers = index[key.removeprefix("trigger-")]
        try:
            for pattern in json.loads(value):
                triggers.append({"lesson": name, "pattern": pattern.lower()})
        except (ValueError, TypeError, AttributeError):
            continue

    # Severity and reminder can follow the trigger in SQLite result order.
    for entries in index.values():
        for entry in entries:
            entry.update(lessons[entry["lesson"]])
    try:
        cache.write_text(json.dumps(index))
    except OSError:
        pass
    return index


def _matches(pattern, text, kind):
    if kind == "error":
        try:
            return re.search(pattern, text) is not None
        except re.error:
            pass
    return pattern in text


def _context(matches, kind):
    if kind == "error":
        lines = ["LESSON ACTIVATION (error matched -- from Agam knowledge graph):"]
        for m in matches:
            lines.append(f"* {m['lesson']} [{m['severity'].upper()}]: {m.get('desc', '')[:120]}")
            lines.append(f"  Error pattern matched: '{m['pattern']}'")
        lines.append("This error has been seen before. Apply the lesson above to fix it.")
    else:
        trigger = "command" if kind == "tool" else "file path"
        lines = ["LESSON ACTIVATION (from Agam knowledge graph -- learn from past experience):"]
        for m in matches:
            lines.append(f"* {m['lesson']} [{m['severity'].upper()}]: {m.get('desc', '')[:200]}")
            if m.get("reminder"):
                lines.append(f"  ACTION: {m['reminder']}")
            lines.append(f"  Triggered by: '{m['pattern']}' matched in {trigger}.")
        lines.append("Apply these lessons to your current action. Do not repeat past mistakes.")
    return "\n".join(lines)


def activate(data, kind, texts):
    """Keep the first matching pattern per lesson and emit up to two unseen lessons."""
    session = data.get("session_id", f"fallback-{os.getppid()}")
    safe_id = session.replace("/", "_").replace("\\", "_")[:64]
    directory = Path(tempfile.gettempdir())
    triggers = _load_trigger_index(directory / f"lesson-triggers-{safe_id}.json")[kind]
    if not triggers:
        return
    seen_file = directory / f"lesson-seen-{safe_id}.txt"
    try:
        seen = {name.strip() for name in seen_file.read_text().splitlines() if name.strip()}
    except OSError:
        seen = set()

    matches = []
    for text in texts:
        lower = text.lower()
        for entry in triggers:
            if entry["lesson"] not in seen and _matches(entry["pattern"], lower, kind):
                matches.append(entry)
                seen.add(entry["lesson"])
    if not matches:
        return
    matches.sort(key=lambda m: SEVERITY.get(m["severity"], 3))
    selected = matches[:2]
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse" if kind == "error" else "PreToolUse",
        "additionalContext": _context(selected, kind),
    }}))
    try:
        with seen_file.open("a") as f:
            for match in selected:
                f.write(match["lesson"] + "\n")
    except OSError:
        pass


def _extract_file_paths(tool_input):
    paths = []
    path = tool_input.get("file_path")
    if isinstance(path, str) and path:
        paths.append(path)
    command = tool_input.get("command")
    if isinstance(command, str):
        paths.extend(re.findall(
            r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$", command, re.MULTILINE
        ))
    return paths


def main():
    data = json.load(sys.stdin)
    tool = data.get("tool_name")
    inputs = data.get("tool_input", {})
    if tool in ("Edit", "Write", "MultiEdit", "apply_patch"):
        paths = _extract_file_paths(inputs)
        if paths:
            activate(data, "file", paths)
    elif tool == "Bash":
        command = inputs.get("command", "")
        if command and len(command) >= 3:
            activate(data, "tool", [command])


if __name__ == "__main__":
    main()
