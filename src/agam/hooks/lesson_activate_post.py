#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
PostToolUse hook: error-reactive lesson activation.

Fires after Bash commands that failed. Matches error output against lesson
trigger-error patterns. Helps the agent self-correct by surfacing relevant
lessons from past experience.

Shares the same trigger cache and session dedup as lesson_activate.py.

Environment variables:
    AGAM_KG_PATH         Path to knowledge graph SQLite DB
                         (default: ~/.claude/knowledge/graph.db)
"""

import json
import os
import re
import sys
import tempfile

DB_PATH = os.environ.get(
    "AGAM_KG_PATH", os.path.expanduser("~/.agam/knowledge/graph.db")
)

# File paths set in main() after parsing session_id from stdin
CACHE_FILE = ""
SEEN_FILE = ""


def _init_paths(session_id):
    """Set session-stable file paths using session_id instead of PID."""
    global CACHE_FILE, SEEN_FILE
    safe_id = session_id.replace("/", "_").replace("\\", "_")[:64]
    CACHE_FILE = os.path.join(tempfile.gettempdir(), f"lesson-triggers-{safe_id}.json")
    SEEN_FILE = os.path.join(tempfile.gettempdir(), f"lesson-seen-{safe_id}.txt")


def load_trigger_index():
    """Both standalone hooks ship together and share one index format."""
    if __package__:
        from .lesson_activate import _load_trigger_index
    else:
        from lesson_activate import _load_trigger_index
    return _load_trigger_index(DB_PATH, CACHE_FILE)


def get_session_seen():
    if not os.path.exists(SEEN_FILE):
        return set()
    try:
        with open(SEEN_FILE) as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def mark_session_seen(names):
    try:
        with open(SEEN_FILE, "a") as f:
            for name in names:
                f.write(name + "\n")
    except OSError:
        pass


def match_error_triggers(error_text, triggers):
    """Match error output against error trigger patterns."""
    error_lower = error_text.lower()
    matched = {}
    for entry in triggers:
        if entry["lesson"] in matched:
            continue
        pattern = entry["pattern"]
        # Support simple regex patterns (e.g., "404.*pypi")
        try:
            if re.search(pattern, error_lower):
                matched[entry["lesson"]] = entry
        except re.error:
            # Fall back to substring match
            if pattern in error_lower:
                matched[entry["lesson"]] = entry

    return list(matched.values())


def main():
    data = json.load(sys.stdin)
    session_id = data.get("session_id", f"fallback-{os.getppid()}")
    _init_paths(session_id)

    tool_name = data.get("tool_name", "")
    # Claude calls this field ``tool_output``; Codex documents
    # ``tool_response``. Prefer the Codex spelling when both are present.
    tool_output = data.get("tool_response", data.get("tool_output", {}))

    # Only activate on failed Bash commands
    if tool_name != "Bash":
        sys.exit(0)

    # Check for failure -- look at stdout/stderr for error indicators
    if isinstance(tool_output, dict):
        stdout = tool_output.get("stdout", "")
        stderr = tool_output.get("stderr", "")
        if not stdout and not stderr:
            stdout = json.dumps(tool_output, ensure_ascii=False)
    else:
        stdout = str(tool_output)
        stderr = ""
    error_text = stdout + "\n" + stderr

    if not error_text or len(error_text.strip()) < 5:
        sys.exit(0)

    # Load trigger index
    index = load_trigger_index()
    if not index.get("error"):
        sys.exit(0)

    # Match
    matched = match_error_triggers(error_text, index["error"])
    if not matched:
        sys.exit(0)

    # Session dedup
    seen = get_session_seen()
    new_matches = [m for m in matched if m["lesson"] not in seen]
    if not new_matches:
        sys.exit(0)

    # Sort by severity, cap at 2
    severity_order = {"high": 0, "medium": 1, "low": 2}
    new_matches.sort(key=lambda m: severity_order.get(m["severity"], 3))
    new_matches = new_matches[:2]

    # Build context
    lines = ["LESSON ACTIVATION (error matched -- from Agam knowledge graph):"]
    for m in new_matches:
        sev = m["severity"].upper()
        desc = m.get("desc", "")[:120]
        lines.append(f"* {m['lesson']} [{sev}]: {desc}")
        lines.append(f"  Error pattern matched: '{m['pattern']}'")
    lines.append("This error has been seen before. Apply the lesson above to fix it.")

    output = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "\n".join(lines)
        }
    }
    print(json.dumps(output))

    mark_session_seen([m["lesson"] for m in new_matches])


if __name__ == "__main__":
    main()
