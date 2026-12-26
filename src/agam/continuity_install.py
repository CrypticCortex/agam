"""Explicit continuity wiring; the default safe integrations stay unchanged."""

from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import stat
import sys
import uuid
from pathlib import Path

from . import conversations
from .agents import _copy


_MARKER = "agam-continuity/conversation_capture.py"


def _atomic_update(path, data):
    if any(parent.is_symlink() for parent in reversed(path.parents)) or path.is_symlink():
        raise OSError("unsafe_update_path")
    if path.exists():
        previous = path.read_bytes()
        if previous == data:
            return None
        backup = path.with_name(path.name + ".bak-" + uuid.uuid4().hex)
        shutil.copy2(path, backup)
    else:
        backup = None
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not mkstemp: it would make a new settings file 0600. 0644 (less the umask) gives
    # a new file the normal, non-group-writable mode; an existing file keeps its own.
    name = path.with_name(".agam-" + uuid.uuid4().hex)
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "wb") as handle:
        if backup:
            os.fchmod(handle.fileno(), stat.S_IMODE(path.stat().st_mode))
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(name, path)
    return backup


def _without_stale_capture(existing, entries, command):
    """Drop this agent's earlier continuity capture hooks (another interpreter or history
    root) for our events; capture hooks generated for other agents are kept."""
    def generated(text):
        # Only the shape wire() writes: <interpreter> -I <.../marker> --agent A --history-root R.
        try:
            words = shlex.split(text)
        except ValueError:
            return None
        if (len(words) == 7 and words[1] == "-I" and words[2].endswith("/" + _MARKER)
                and words[3] == "--agent" and words[5] == "--history-root"):
            return words[4]
        return None

    agent = generated(command)

    def stale(handler):
        return (isinstance(handler, dict) and isinstance(handler.get("command"), str)
                and handler["command"] != command and agent is not None and generated(handler["command"]) == agent)
    result = copy.deepcopy(existing)
    section = result.get("hooks") if isinstance(result, dict) else None
    for event in entries if isinstance(section, dict) else ():
        blocks = section.get(event)
        if not isinstance(blocks, list):
            continue
        kept = []
        for block in blocks:
            if stale(block):
                continue
            if isinstance(block, dict) and isinstance(block.get("hooks"), list) and any(stale(handler) for handler in block["hooks"]):
                block["hooks"] = [handler for handler in block["hooks"] if not stale(handler)]
                if not block["hooks"]:
                    continue
            kept.append(block)
        section[event] = kept
    return result


def _read_settings(path, limit=5 * 1024 * 1024):
    """Read the user's own agent settings. Unlike continuity policy, this file
    is not a trust anchor, so a group-writable mode (umask 002) is accepted."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        state = os.fstat(descriptor)
        if not stat.S_ISREG(state.st_mode) or state.st_size > limit:
            raise ValueError("continuity_unreadable_settings")
        raw = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("continuity_unreadable_settings")
    return value


def wire(*, home, agent, history_root):
    policy = conversations.load_policy(history_root)
    if not isinstance(agent, str) or agent not in conversations.AGENTS or policy is None or agent not in policy["agents"]:
        raise ValueError("continuity_policy_required")
    folder = Path(home) / ("." + agent)
    configuration = folder / ("settings.json" if agent == "claude" else "hooks.json")
    if any(parent.is_symlink() for parent in reversed(configuration.parents)) or configuration.is_symlink():
        raise OSError("unsafe_configuration")
    existing = _read_settings(configuration) if configuration.exists() else {}
    hooks_dir = folder / "hooks" / "agam-continuity"
    script = hooks_dir / "conversation_capture.py"
    command = shlex.join([sys.executable, "-I", str(script), "--agent", agent, "--history-root", str(Path(os.path.abspath(history_root)))])
    if agent == "cursor":
        from .cursor_hooks_merger import merge_hooks
        entries = {event: [{"command": command, "timeout": 10}] for event in ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse")}
    else:
        if agent == "claude":
            from .settings_merger import merge_hooks
        else:
            from .codex_hooks_merger import merge_hooks
        entries = {event: [{"hooks": [{"type": "command", "command": command, "timeout": 10}]}] for event in ("SessionStart", "UserPromptSubmit", "Stop")}
        # Edit events feed live activity traces (activity.py): PreToolUse gives an overlap note,
        # PostToolUse records the edit once it ran. The hook never blocks an edit.
        edit_tools = "Edit|Write|MultiEdit|NotebookEdit" if agent == "claude" else "apply_patch"
        for event in ("PreToolUse", "PostToolUse"):
            entries[event] = [{"matcher": edit_tools, "hooks": [{"type": "command", "command": command, "timeout": 10}]}]
    merged = merge_hooks(_without_stale_capture(existing, entries, command), entries)
    data = (json.dumps(merged, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    # Modules first: the new hook script imports them, and a hook may run between the two copies.
    _copy.copy_files(["conversations.py", "continuity.py", "activity.py", "work_memory.py", "history_view.py", "recall_receipts.py"], Path(__file__).parent, hooks_dir, executable=False)
    _copy.copy_files(["conversation_capture.py"], _copy.hooks_src(), hooks_dir, executable=True)
    backup = _atomic_update(configuration, data)
    return {"agent": agent, "configured": True, "restart_required": True,
            "policy": policy["agents"][agent]["profile"], "backup": str(backup) if backup else None,
            "permissions_changed": False}
