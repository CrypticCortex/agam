"""Shared paths, agent targets and settings inspection for the command line."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .agents import TARGETS

SUPPORTED_AGENT_TARGETS = tuple(TARGETS)


def _operator_allowed() -> bool:
    if os.environ.get("AGAM_RECALL_AGENT", "").strip().lower() not in ("", "claude"):
        print("The operator graph tool is unavailable in scoped recall.", file=sys.stderr)
        return False
    return True


def _home() -> Path:
    """Resolve ``$HOME`` lazily so tests can monkeypatch it per call."""
    return Path(os.path.expanduser("~"))


def _dedupe_targets(targets: list[str]) -> list[str]:
    return list(dict.fromkeys(targets))


def _target_hint() -> str:
    return " or ".join(f"--target {name}" for name in SUPPORTED_AGENT_TARGETS)


def _choose_targets(names: list[str], *, installing: bool) -> list[str]:
    """Ask about all detected agents. An empty selection cancels the operation."""
    import questionary

    prompt = "Install agam for:" if installing else "Uninstall Agam for:"
    if set(names) == {"claude", "cursor"}:
        chosen = questionary.select(
            prompt,
            choices=[
                questionary.Choice("Claude only", value=["claude"]),
                questionary.Choice("Cursor only", value=["cursor"]),
                questionary.Choice(
                    "Both Claude + Cursor (recommended)", value=["claude", "cursor"]
                ),
            ],
        ).ask()
    else:
        chosen = questionary.checkbox(
            prompt,
            choices=[
                questionary.Choice(name.title(), value=name, checked=installing)
                for name in names
            ],
        ).ask()
    return _dedupe_targets(chosen or [])


def _format_size(n_bytes: int) -> str:
    """Human-readable byte count. KB/MB/GB, one decimal."""
    size = float(n_bytes)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _hook_commands(path: Path) -> list[str]:
    """Return flat and nested command handlers from an agent hook config."""
    from .hook_config import commands, read_config

    hooks = read_config(path).get("hooks", {})
    if not isinstance(hooks, dict):
        raise TypeError(f"{path} hooks must be a JSON object")
    return [
        command
        for entries in hooks.values()
        if isinstance(entries, list)
        for entry in entries
        for command in commands(entry)
    ]


def _file_mentions_any(path: Path, markers: tuple[str, ...]) -> bool:
    if not path.exists():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return any(marker in text for marker in markers)
