"""Explicit continuity wiring; the default safe integrations stay unchanged."""

from __future__ import annotations

import filecmp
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
from .hook_config import read_config, remove_commands


_MARKER = "agam-continuity/conversation_capture.py"
# Every module the copied hook imports; the hooks run from one folder.
_MODULES = ["repo_identity.py", "conversations.py", "continuity.py", "activity.py", "cursor_activity.py", "work_memory.py", "history_view.py",
            "recall_receipts.py", "failures.py", "code_evidence.py", "evidence_claims.py", "preferences.py"]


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


def _capture_agent(text, *, script=None):
    """Recognize the exact command that wire writes, including shell quoting."""
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    if (
        len(words) == 7 and words[1] == "-I" and words[2].endswith("/" + _MARKER)
        and words[3] == "--agent" and words[5] == "--history-root"
        and Path(words[0]).is_absolute() and Path(words[6]).is_absolute()
        and (script is None or words[2] == str(script)) and shlex.join(words) == text
    ):
        return words[4]
    return None


def _remove_stale_capture(existing, entries, command):
    """Replace just this agent's earlier interpreter or history root."""
    agent = _capture_agent(command)
    if agent is not None:
        remove_commands(
            existing,
            lambda old: old != command and _capture_agent(old) == agent,
            events=set(entries),
        )


def unwire(configuration: Path, agent: str, *, apply: bool = False) -> bool:
    """Remove this agent's capture hooks even if its history policy is gone."""
    if not configuration.exists():
        return False
    folder = configuration.parent / "hooks" / "agam-continuity"
    script = folder / "conversation_capture.py"
    config = read_config(configuration)
    changed = remove_commands(config, lambda cmd: _capture_agent(cmd, script=script) == agent)
    if changed and (configuration.is_symlink() or any(p.is_symlink() for p in configuration.parents)):
        raise OSError("unsafe_configuration")
    if not changed or not apply:
        return changed

    data = (json.dumps(config, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    _atomic_update(configuration, data)
    # A wrapper or a locally edited copy may still depend on the entire bundle.
    if b"agam-continuity" in data or folder.parent.is_symlink() or folder.is_symlink():
        return True
    package = Path(__file__).parent
    originals = [package / "hooks" / script.name, *(package / name for name in _MODULES)]
    for original in originals:
        copy = folder / original.name
        if copy.is_symlink():
            return True
        if copy.exists() and (not original.is_file() or not filecmp.cmp(copy, original, shallow=False)):
            return True
    for original in originals:
        (folder / original.name).unlink(missing_ok=True)
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
    return True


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
    package = Path(__file__).parent
    # copy_files skips a file that is not there, so check first.
    missing = [name for name in _MODULES if not (package / name).is_file()]
    if missing:
        raise FileNotFoundError("continuity_module_missing: " + ", ".join(missing))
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
        entries = {event: [{"command": command, "timeout": 10}] for event in ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse", "afterFileEdit")}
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
        # Failed approaches (failures.py). A separate group, so wiring again over an older install only adds it.
        bash = {"matcher": "Bash", "hooks": [{"type": "command", "command": command, "timeout": 10}]}
        entries["PreToolUse"].append(bash)
        if agent == "claude":
            # Codex has no failure event, and its docs do not say where a PostToolUse exit code is.
            entries["PostToolUseFailure"] = [bash]
            entries["PostToolUse"].append(bash)
    _remove_stale_capture(existing, entries, command)
    merged = merge_hooks(existing, entries)
    data = (json.dumps(merged, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    # Modules first: the new hook script imports them, and a hook may run between the two copies.
    _copy.copy_files(_MODULES, package, hooks_dir, executable=False)
    _copy.copy_hooks(["conversation_capture.py"], hooks_dir)
    backup = _atomic_update(configuration, data)
    result = {"agent": agent, "configured": True, "restart_required": True,
            "policy": policy["agents"][agent]["profile"], "backup": str(backup) if backup else None,
            "permissions_changed": False}
    return result
