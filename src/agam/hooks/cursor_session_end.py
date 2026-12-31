#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# ///
"""Cursor ``sessionEnd`` hook: enqueue a finished session for the watchdog.

By session end Cursor has fully flushed the transcript, so this is the reliable
point to decide whether a session was real work and, if so, enqueue it for the
shared watchdog (same queue Claude's session_close writes to). The watchdog then
runs graph_update + the LLM work-log/sync pass on the complete transcript.

Input (stdin JSON): ``{session_id, reason, duration_ms, ...}`` + common schema
``{transcript_path, workspace_roots, ...}``.

Environment:
    AGAM_DATA_HOME   Shared data root (default ~/.agam). Queue lives at
                     $AGAM_DATA_HOME/queue/.
    AGAM_TOOLS_DIR   Dir holding pending_queue.py.
    CURSOR_TRANSCRIPT_PATH  Fallback for transcript_path.
    CURSOR_PROJECT_DIR      Fallback for workspace_roots.
"""

import json
import os
import pathlib
import re
import sys

_HOOK_DIR = pathlib.Path(__file__).resolve().parent
_EDIT_RE = re.compile(r'"(?:Write|StrReplace|Edit|MultiEdit|EditNotebook|file_path)"')
_SIGNAL_RE = re.compile(
    r"\b(shipped|deployed|committed|decided|fixed|broke|learned|built|"
    r"resolved|debugged|implemented|merged|released)\b",
    re.IGNORECASE,
)


def _data_home() -> pathlib.Path:
    env = os.environ.get("AGAM_DATA_HOME")
    return pathlib.Path(env) if env else pathlib.Path(os.path.expanduser("~/.agam"))


def _tools_dir() -> pathlib.Path:
    env = os.environ.get("AGAM_TOOLS_DIR")
    if env:
        return pathlib.Path(env)
    for cand in (_HOOK_DIR.parent / "tools" / "agam", _HOOK_DIR.parent / "tools"):
        if (cand / "pending_queue.py").exists():
            return cand
    return _HOOK_DIR.parent / "tools" / "agam"


def _should_enqueue(path: str) -> bool:
    """Count user turns in JSONL, but scan raw text for Cursor's varied tool formats."""
    turns_needed = 6
    edited = False
    tail = ""
    try:
        with open(path, errors="replace") as transcript:
            for line in transcript:
                tail = (tail + line)[-20_000:]
                if not edited and _EDIT_RE.search(line):
                    edited = True
                if not turns_needed:
                    continue
                try:
                    event = json.loads(line.strip())
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("role") == "user":
                    turns_needed -= 1
    except OSError:
        return False
    return turns_needed == 0 and edited and _SIGNAL_RE.search(tail) is not None


def _workspace_root(data: dict) -> str:
    roots = data.get("workspace_roots") or []
    if isinstance(roots, list) and roots:
        return roots[0]
    return os.environ.get("CURSOR_PROJECT_DIR", "")


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0

    transcript = data.get("transcript_path") or os.environ.get("CURSOR_TRANSCRIPT_PATH")
    if not isinstance(transcript, str) or not _should_enqueue(transcript):
        return 0

    tools_dir = _tools_dir()
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))

    try:
        import pending_queue as pq  # type: ignore[import-not-found]
    except ImportError:
        return 0

    # History and graph retraction must identify the same conversation.
    session_id = data.get("conversation_id") or data.get("session_id") or "cursor-unknown"
    workspace = _workspace_root(data)
    queue_dir = _data_home() / "queue"
    try:
        pq.enqueue_file(
            queue_dir,
            session_id=session_id,
            transcript_path=transcript,
            cwd=workspace,
            context="cursor",
            agent="cursor",
        )
    except Exception:
        pass  # never block session close on enqueue failure
    return 0


if __name__ == "__main__":
    sys.exit(main())
