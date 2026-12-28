"""Common operations for the JSON hook files owned by each agent."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any


def read_config(path: Path) -> dict[str, Any]:
    """Start with an empty object for a missing or blank settings file."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    config = json.loads(raw) if raw.strip() else {}
    if not isinstance(config, dict):
        raise TypeError(f"{path} root must be a JSON object")
    return config


def write_config(path: Path, config: dict[str, Any]) -> None:
    """Replace one settings file atomically, keeping the original on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".json.tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def commands(group: object) -> list[str]:
    """Extract commands from a flat handler or a group of handlers."""
    if not isinstance(group, dict):
        return []
    handlers = group.get("hooks")
    return [
        handler["command"]
        for handler in (handlers if isinstance(handlers, list) else [group])
        if isinstance(handler, dict) and isinstance(handler.get("command"), str)
    ]


def merge_groups(
    existing: dict[str, Any],
    new_hooks: dict[str, list[dict[str, Any]]],
    *,
    normalize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge Claude or Codex handlers once per (event, matcher, command)."""
    if not isinstance(existing, dict):
        raise TypeError("existing hooks config must be an object")

    result = copy.deepcopy(existing)
    section = result.setdefault("hooks", {})
    if not isinstance(section, dict):
        raise TypeError("hooks must be an object")

    for event, groups in new_hooks.items():
        if not isinstance(groups, list):
            raise TypeError(f"new_hooks[{event!r}] must be a list")

        existing_groups = section.setdefault(event, [])
        if not isinstance(existing_groups, list):
            raise TypeError(f"hooks[{event!r}] must be a list")

        identities = {
            (group.get("matcher", ""), command)
            for group in existing_groups
            if isinstance(group, dict) and isinstance(group.get("matcher", ""), str)
            for command in commands(group)
        }
        for candidate in groups:
            if not isinstance(candidate, dict):
                raise TypeError(f"new_hooks[{event!r}] entries must be objects")
            group = copy.deepcopy(candidate)
            if normalize:
                group = normalize(group)
            handlers = group.get("hooks")
            if not isinstance(handlers, list):
                raise TypeError(
                    f"new_hooks[{event!r}] entries must contain a hooks list"
                )

            matcher = group.get("matcher", "")
            if not isinstance(matcher, str):
                raise TypeError(f"new_hooks[{event!r}] matcher must be a string")

            novel_handlers: list[dict[str, Any]] = []
            for handler in handlers:
                command = handler.get("command") if isinstance(handler, dict) else None
                if not isinstance(command, str):
                    raise TypeError(
                        f"new_hooks[{event!r}] command handlers need a command"
                    )
                identity = (matcher, command)
                if identity in identities:
                    continue
                novel_handlers.append(handler)
                identities.add(identity)

            if novel_handlers:
                group["hooks"] = novel_handlers
                existing_groups.append(group)

    return result


def remove_commands(
    config: dict[str, Any],
    matches: Callable[[str], bool],
    *,
    events: set[str] | None = None,
) -> bool:
    """Remove matching flat or grouped handlers and report whether any changed."""
    section = config.get("hooks")
    if not isinstance(section, dict):
        return False
    changed = False

    def owned(handler: object) -> bool:
        command = handler.get("command") if isinstance(handler, dict) else None
        return isinstance(command, str) and matches(command)

    for event, groups in list(section.items()):
        if not isinstance(groups, list) or (events is not None and event not in events):
            continue
        kept = []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(handlers, list):
                remaining = [item for item in handlers if not owned(item)]
                if remaining or not handlers:
                    kept.append({**group, "hooks": remaining})
            elif not owned(group):
                kept.append(group)
        if kept == groups:
            continue
        changed = True
        if kept:
            section[event] = kept
        else:
            del section[event]
    return changed
