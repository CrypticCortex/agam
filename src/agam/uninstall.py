"""Detect integrations and remove only Agam-owned installation files."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
from pathlib import Path

from .agents import TARGETS
from .agents.claude import CLAUDE_HOOK_FILES
from .agents.codex import CODEX_HOOK_FILES
from .agents.cursor import CURSOR_HOOK_FILES
from .cli_common import _choose_targets, _dedupe_targets, _home, _target_hint
from .hook_config import read_config, remove_commands, write_config


_LEGACY_CLAUDE = (
    "agam-watchdog.sh",
    "agam-watchdog-inner.py",
    "graph-recall.py",
    "graph-update.py",
    "session-close-hook.py",
    "lesson-activate.py",
    "lesson-activate-post.py",
)
_LEGACY_CODEX = ("codex_stop.py", "lesson_activate.py", "lesson_activate_post.py")
_INTERPRETER = re.compile(r"python[0-9.]*|uv|bash|sh|zsh")
_ENV_KEYS = {
    "claude": (
        "AGAM_DATA_HOME",
        "AGAM_HOME",
        "AGAM_KG_PATH",
        "AGAM_TOOLS_DIR",
        "AGAM_HOOKS_DIR",
        "AGAM_USER_ENTITY",
        "AGAM_RECALL_AGENT",
    ),
    "cursor": ("AGAM_DATA_HOME", "AGAM_KG_PATH", "AGAM_TOOLS_DIR"),
}


def _interpreted_script(tokens: list[str]) -> str | None:
    """Return the script that a hand-written ``python3 <script>`` hook runs."""
    if tokens[:2] == ["[", "-x"] and tokens[3:5] == ["]", "&&"]:
        tokens = tokens[5:]
    if not tokens or not _INTERPRETER.fullmatch(Path(tokens[0]).name):
        return None
    for token in tokens[1:]:
        if token != "run" and not token.startswith("-"):
            return os.path.expandvars(os.path.expanduser(token))
    return None


def _clean_config(
    path: Path, agent: str, scripts: list[Path], *, apply: bool = False
) -> bool:
    """Remove managed commands and environment entries, leaving user hooks intact."""
    config = read_config(path)
    names = {script.name for script in scripts}
    paths = {str(script) for script in scripts}
    if agent == "codex":
        # Install records absolute paths after resolving a relocated ~/.codex.
        root = path.parent.resolve() / "hooks" / "agam"
        paths.update(str(root / name) for name in names)

    def managed(command: str) -> bool:
        if command in paths:  # Cursor writes raw paths, including spaces.
            return True
        try:
            tokens = shlex.split(command)
        except ValueError:
            return False
        # Legacy Claude and Cursor registrations may point to a previous home.
        match tokens:
            case [script] | ["[", "-x", script, "]", "&&", *_]:
                return script in paths if agent == "codex" else Path(script).name in names
        # The script is about to be deleted, so its hook must go too.
        return _interpreted_script(tokens) in paths

    changed = remove_commands(config, managed)
    env = config.get("env")
    if isinstance(env, dict):
        for key in _ENV_KEYS.get(agent, ()):
            if key in env:
                del env[key]
                changed = True
    if changed and apply:
        write_config(path, config)
    return changed


def _resolve_uninstall_targets(
    args: argparse.Namespace,
    *,
    installed: list[str],
) -> list[str]:
    """Decide which agent wiring to remove."""
    explicit = getattr(args, "target", None)
    if explicit:
        return _dedupe_targets(list(explicit))
    if not installed:
        return []
    if len(installed) == 1:
        print(f"[agam uninstall] detected installed agent: {installed[0]}")
        return installed
    if sys.stdin.isatty():
        try:
            return _choose_targets(installed, installing=False)
        except Exception:  # noqa: BLE001 -- terminal cannot show the prompt
            pass
    print(
        f"[agam uninstall] detected {','.join(installed)}; uninstalling all. "
        f"Use {_target_hint()} to limit."
    )
    return installed


def _cmd_uninstall(args: argparse.Namespace) -> int:
    """Preview or remove the selected integrations. Only the last owns shared data."""
    import shutil
    import subprocess
    from datetime import datetime, timezone

    home = _home()
    claude = home / ".claude"
    cursor = home / ".cursor"
    codex = home / ".codex"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    # Detection and cleanup use the same paths, including pre-migration names.
    scripts = {
        "claude": [
            claude / "hooks" / name for name in (*CLAUDE_HOOK_FILES, *_LEGACY_CLAUDE)
        ],
        "cursor": [cursor / "hooks" / name for name in CURSOR_HOOK_FILES],
        "codex": [
            codex / "hooks" / "agam" / name
            for name in (*CODEX_HOOK_FILES, *_LEGACY_CODEX)
        ],
    }
    configs = {
        name: target().hook_config_path(home) for name, target in TARGETS.items()
    }
    legacy = (claude / "agam", claude / "knowledge")
    from .continuity_install import unwire

    include_history = getattr(args, "include_history_hooks", False)
    history_hooks = set()
    configured = set()
    installed = []
    owned = {}
    broken = {}
    for name, config in configs.items():
        try:
            if _clean_config(config, name, scripts[name]):
                configured.add(name)
            if include_history and unwire(config, name):
                history_hooks.add(name)
        except (OSError, ValueError, TypeError) as error:
            broken[name] = error
        files = [*scripts[name], config.parent / "tools" / "agam"]
        owned[name] = [path for path in files if path.exists()]
        if (
            owned[name]
            or name in configured
            or name in broken  # Unknown state: keep the shared data.
            or (name == "claude" and any(p.exists() for p in legacy))
        ):
            installed.append(name)

    # Optional history wiring alone does not own the shared graph or services.
    detected = [name for name in configs if name in installed or name in history_hooks]
    targets = set(_resolve_uninstall_targets(args, installed=detected))
    for name, error in broken.items():
        print(
            f"[agam uninstall] cannot inspect {configs[name]}: {error}", file=sys.stderr
        )
    if targets & broken.keys():
        return 1
    remove_shared = bool(installed) and targets.issuperset(installed)
    data_action = "delete" if args.purge else "move"
    plan: list[tuple[str, Path]] = []
    if "codex" in targets:
        from .codex_permissions_merger import (
            PermissionProfileError,
            remove_permission_profiles,
        )

        config = codex / "config.toml"
        try:
            if remove_permission_profiles(config, dry_run=True):
                plan.append(("clean-codex-permissions", config))
        except PermissionProfileError as error:
            print(f"[agam uninstall] {error.code}", file=sys.stderr)
            return 1

    if "claude" in targets:
        plan.extend((data_action, path) for path in legacy if path.exists())
    for name, config in configs.items():
        if name in targets:
            if name in history_hooks:
                plan.append(("clean-history", config))
            plan.extend(("delete", path) for path in owned[name])
            if name in configured:
                plan.append(("clean-hooks", config))

    plist_path = home / "Library" / "LaunchAgents" / "com.agam.watchdog.plist"
    remove_systemd = False
    if remove_shared and sys.platform == "linux":
        from agam import linux_watchdog

        remove_systemd = linux_watchdog.installed(home)
    remove_ui = False
    if remove_shared:
        from agam.web import service as ui_service

        remove_ui = ui_service.installed(home)
        for data_dir in (home / ".agam", claude / "cursor-agam"):
            if not data_dir.exists():
                continue
            plan.append((data_action, data_dir))
    if remove_shared and plist_path.exists():
        plan.append(("delete-plist", plist_path))

    if not plan and not remove_systemd and not remove_ui:
        print("[agam uninstall] nothing to remove. Agam isn't installed here.")
        return 0

    if not args.confirm:
        print("[agam uninstall] DRY RUN. Would do:")
        if remove_systemd:
            print(
                f"  stop and remove Agam user timer and service: {linux_watchdog.unit_dir(home)}"
            )
        if remove_ui:
            print("  stop and remove the Agam web UI service")
        for action, p in plan:
            verb = {
                "move": "move to .uninstalled-<ts>/",
                "delete": "delete",
                "delete-plist": "unload + delete launchd plist",
                "clean-history": "remove history hooks and unmodified copies",
                "clean-hooks": f"remove Agam hook entries from {p.name}",
                "clean-codex-permissions": "remove Agam permission profiles",
            }[action]
            print(f"  {verb}: {p}")
        if args.purge:
            print("[agam uninstall] --purge will permanently delete data.")
        print("[agam uninstall] re-run with --confirm to proceed.")
        return 0

    # Do not move the queue or unhook agents while a service may still be running.
    if remove_systemd:
        try:
            linux_watchdog.uninstall(home)
        except OSError as exc:
            print(f"[agam uninstall] systemd cleanup failed: {exc}", file=sys.stderr)
            return 1
        print("[agam uninstall] removed Agam user timer and service")

    if remove_ui:
        try:
            ui_service.uninstall(home)
        except OSError as exc:
            print(f"[agam uninstall] web UI cleanup failed: {exc}", file=sys.stderr)
            return 1
        print("[agam uninstall] removed the web UI service")

    errors: list[str] = []
    for action, p in plan:
        try:
            if action == "clean-codex-permissions":
                remove_permission_profiles(p)
                print(f"[agam uninstall] cleaned: {p}")
            elif action == "move":
                backup = p.parent / f"{p.name}.uninstalled-{timestamp}"
                shutil.move(str(p), str(backup))
                print(f"[agam uninstall] moved: {p} -> {backup}")
            elif action == "delete":
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                print(f"[agam uninstall] deleted: {p}")
            elif action == "delete-plist":
                uid = os.getuid()
                # bootout is the launchctl 2.x way to unload. May fail if
                # not loaded; ignore that case.
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{uid}/com.agam.watchdog"],
                    capture_output=True,
                )
                p.unlink()
                print(f"[agam uninstall] unloaded + deleted: {p}")
            elif action in ("clean-hooks", "clean-history"):
                agent = next(name for name, path in configs.items() if path == p)
                if action == "clean-history":
                    unwire(p, agent, apply=True)
                else:
                    _clean_config(p, agent, scripts[agent], apply=True)
                print(f"[agam uninstall] cleaned: {p}")
        except Exception as exc:  # noqa: BLE001
            msg = f"  {action} {p}: {exc}"
            errors.append(msg)
            print(f"[agam uninstall] FAILED: {msg}", file=sys.stderr)

    if errors:
        print(
            f"[agam uninstall] completed with {len(errors)} error(s). "
            f"Inspect manually if you want a clean slate.",
            file=sys.stderr,
        )
        return 1

    print("[agam uninstall] done.")
    return 0
