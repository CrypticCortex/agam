"""Merge flat or grouped hook entries into Claude's nested settings format."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Any

from .hook_config import merge_groups, read_config, remove_commands, write_config


def _normalize_block(entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize a fresh copy of a Claude block before deduplication."""
    if isinstance(entry.get("hooks"), list):
        entry.setdefault("matcher", "")
        for handler in entry["hooks"]:
            handler.setdefault("type", "command")
        return entry
    if "command" not in entry:
        raise ValueError("hook entry must contain 'command' or a nested 'hooks' list")
    handler = {"type": entry.get("type", "command"), "command": entry["command"]}
    if "timeout" in entry:
        handler["timeout"] = entry["timeout"]
    return {"matcher": entry.get("matcher", ""), "hooks": [handler]}


def merge_hooks(
    existing_settings: dict[str, Any],
    new_hooks: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Return a copy with new Claude hooks merged by event, matcher and command."""
    return merge_groups(existing_settings, new_hooks, normalize=_normalize_block)


# Single source of truth for the Agam hook set: (event, script filename,
# matcher). Both the live registration map and the legacy-command set are
# derived from this, so the two can never drift. lesson_activate fires under
# two matchers (Bash -> command-pattern lessons, Edit|Write|MultiEdit ->
# file-path lessons), hence two rows for the same script.
_AGAM_HOOKS: tuple[tuple[str, str, str], ...] = (
    ("UserPromptSubmit", "graph_recall.py", ""),
    ("Stop", "graph_update.py", ""),
    ("Stop", "session_close.py", ""),
    ("PreToolUse", "lesson_activate.py", "Bash"),
    ("PreToolUse", "lesson_activate.py", "Edit|Write|MultiEdit"),
    ("PostToolUse", "lesson_activate_post.py", "Bash"),
)


def _guarded(script: Path) -> str:
    """Skip absent scripts; exec preserves the exit code of blocking hooks."""
    p = shlex.quote(str(script))
    return f"[ -x {p} ] && exec {p} || true"


def _agam_hook_entries(hooks_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Canonical hook entries with quoted absolute paths."""
    hooks_dir = Path(hooks_dir)
    entries: dict[str, list[dict[str, Any]]] = {}
    for event, filename, matcher in _AGAM_HOOKS:
        entries.setdefault(event, []).append(
            {"command": _guarded(hooks_dir / filename), "matcher": matcher}
        )
    return entries


def merge_hooks_into_settings(
    settings_path: str | os.PathLike[str],
    hooks_dir: str | os.PathLike[str],
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read settings.json, merge Agam hooks, write back atomically.

    If ``settings_path`` does not exist, starts from ``{}``. The write
    uses a sibling tempfile + ``os.replace`` so a crash mid-write leaves
    the original file untouched.

    Returns the merged settings dict for inspection (useful in tests).
    """
    settings_path = Path(settings_path)
    hooks_dir = Path(hooks_dir)

    existing = read_config(settings_path)
    # Guarded commands replace legacy bare paths.
    legacy = {str(hooks_dir / filename) for _, filename, _ in _AGAM_HOOKS}
    remove_commands(existing, legacy.__contains__)
    merged = merge_hooks(existing, _agam_hook_entries(hooks_dir))
    if env:
        current = merged.setdefault("env", {})
        if not isinstance(current, dict):
            raise TypeError(f"{settings_path} 'env' must be an object")
        current.update(env)
    write_config(settings_path, merged)
    return merged
