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
    # mkstemp would force 0600. A new file is never group/world writable, so the
    # next wire can still read it back through the trusted-file check.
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
    """Drop earlier continuity capture hooks (e.g. another interpreter path) for our events."""
    def stale(handler):
        return (isinstance(handler, dict) and isinstance(handler.get("command"), str)
                and _MARKER in handler["command"] and handler["command"] != command)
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


def wire(*, home, agent, history_root):
    policy = conversations.load_policy(history_root)
    if not isinstance(agent, str) or agent not in conversations.AGENTS or policy is None or agent not in policy["agents"]:
        raise ValueError("continuity_policy_required")
    folder = Path(home) / ("." + agent)
    configuration = folder / ("settings.json" if agent == "claude" else "hooks.json")
    if any(parent.is_symlink() for parent in reversed(configuration.parents)) or configuration.is_symlink():
        raise OSError("unsafe_configuration")
    existing = conversations._read_json(configuration, limit=5 * 1024 * 1024) if configuration.exists() else {}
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
    merged = merge_hooks(_without_stale_capture(existing, entries, command), entries)
    data = (json.dumps(merged, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    _copy.copy_files(["conversation_capture.py"], _copy.hooks_src(), hooks_dir, executable=True)
    _copy.copy_files(["conversations.py", "continuity.py"], Path(__file__).parent, hooks_dir, executable=False)
    backup = _atomic_update(configuration, data)
    return {"agent": agent, "configured": True, "restart_required": True,
            "policy": policy["agents"][agent]["profile"], "backup": str(backup) if backup else None,
            "permissions_changed": False}
