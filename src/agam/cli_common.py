"""Shared paths, agent targets and settings inspection for the command line."""

from __future__ import annotations

import os
from pathlib import Path


SUPPORTED_AGENT_TARGETS = ("claude", "cursor", "codex")


def _home() -> Path:
    """Resolve ``$HOME`` lazily so tests can monkeypatch it per call."""
    return Path(os.path.expanduser("~"))


def _dedupe_targets(targets: list[str]) -> list[str]:
    out: list[str] = []
    for target in targets:
        if target not in out:
            out.append(target)
    return out


def _target_hint() -> str:
    return " or ".join(f"--target {name}" for name in SUPPORTED_AGENT_TARGETS)


def _format_size(n_bytes: int) -> str:
    """Human-readable byte count. KB/MB/GB, one decimal."""
    size = float(n_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _hook_commands(path: Path) -> list[str]:
    """Return flat and nested command handlers from an agent hook config."""
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError(f"{path} root must be a JSON object")
    hooks = payload.get("hooks", {})
    if not isinstance(hooks, dict):
        raise TypeError(f"{path} hooks must be a JSON object")
    commands: list[str] = []
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            command = entry.get("command")
            if isinstance(command, str):
                commands.append(command)
            inner = entry.get("hooks", [])
            if not isinstance(inner, list):
                continue
            for handler in inner:
                if not isinstance(handler, dict):
                    continue
                command = handler.get("command")
                if isinstance(command, str):
                    commands.append(command)
    return commands


def _file_mentions_any(path: Path, markers: tuple[str, ...]) -> bool:
    if not path.exists():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return any(marker in text for marker in markers)
