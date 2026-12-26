"""Detect integrations and remove only Agam-owned installation files."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .cli_common import _dedupe_targets, _file_mentions_any, _home, _target_hint


def _detect_uninstall_targets(
    *,
    home: Path,
    claude: Path,
    claude_hook_files: list[Path],
    cursor_hook_files: list[Path],
    codex_hook_files: list[Path],
) -> list[str]:
    """Best-effort detection of which agent wirings are installed."""
    cursor = home / ".cursor"
    codex = home / ".codex"
    out: list[str] = []
    if (
        (claude / "agam").exists()
        or (claude / "knowledge").exists()
        or (claude / "tools" / "agam").exists()
        or any(p.exists() for p in claude_hook_files)
        or _file_mentions_any(
            claude / "settings.json",
            (
                "graph_recall",
                "graph_update",
                "session_close",
                "lesson_activate",
                "agam_watchdog",
                "AGAM_DATA_HOME",
                "AGAM_KG_PATH",
                "AGAM_USER_ENTITY",
            ),
        )
    ):
        out.append("claude")
    if (
        (cursor / "tools" / "agam").exists()
        or any(p.exists() for p in cursor_hook_files)
        or _file_mentions_any(
            cursor / "hooks.json",
            ("cursor_stop.py", "cursor_session_end.py", "/tools/agam/"),
        )
    ):
        out.append("cursor")
    if (
        (codex / "tools" / "agam").exists()
        or any(p.exists() for p in codex_hook_files)
        or _file_mentions_any(
            codex / "hooks.json",
            tuple(str(path) for path in codex_hook_files),
        )
    ):
        out.append("codex")
    return out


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
    if not sys.stdin.isatty():
        print(
            f"[agam uninstall] detected {','.join(installed)}; uninstalling all. "
            f"Use {_target_hint()} to limit."
        )
        return installed
    try:
        import questionary  # type: ignore[import-not-found]

        if set(installed) == {"claude", "cursor"} and len(installed) == 2:
            chosen = questionary.select(
                "Uninstall Agam for:",
                choices=[
                    questionary.Choice("Claude only", value=["claude"]),
                    questionary.Choice("Cursor only", value=["cursor"]),
                    questionary.Choice(
                        "Both Claude + Cursor (recommended)",
                        value=["claude", "cursor"],
                    ),
                ],
            ).ask()
        else:
            chosen = questionary.checkbox(
                "Uninstall Agam for:",
                choices=[
                    questionary.Choice(name.title(), value=name)
                    for name in installed
                ],
            ).ask()
        if chosen is None:
            return []
        return _dedupe_targets(list(chosen))
    except Exception:  # noqa: BLE001 -- non-interactive / no questionary
        pass
    print(
        f"[agam uninstall] detected {','.join(installed)}; uninstalling all. "
        f"Use {_target_hint()} to limit."
    )
    return installed


def _cmd_uninstall(args: argparse.Namespace) -> int:
    """Uninstall Agam from this machine.

    Default behavior is "soft uninstall": move all Agam-managed files into
    a timestamped ``.uninstalled-<ts>/`` subdirectory rather than delete.
    The user can recover by moving them back. Add ``--purge`` to delete.

    Always unregisters hooks from settings.json (preserving any non-Agam
    hook entries the user added) and unloads the launchd plist on macOS.
    Requires ``--confirm`` to actually run; default prints a dry run.
    """
    import json as _json
    import shutil
    import subprocess
    from datetime import datetime, timezone

    home = _home()
    claude = home / ".claude"
    cursor = home / ".cursor"
    codex = home / ".codex"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    # File set Agam owns. Mirror of the installer's writes. Identity files
    # + KG land in their own backup directories; hook + tool files just get
    # removed (they have no user data).
    hook_files = [
        claude / "hooks" / "agam_watchdog.sh",
        claude / "hooks" / "agam_watchdog_inner.py",
        claude / "hooks" / "graph_recall.py",
        claude / "hooks" / "graph_update.py",
        claude / "hooks" / "session_close.py",
        claude / "hooks" / "lesson_activate.py",
        claude / "hooks" / "lesson_activate_post.py",
        # Dash-named legacy filenames (the personal setup uses these); we
        # don't ship them in this repo but the uninstaller cleans both shapes.
        claude / "hooks" / "agam-watchdog.sh",
        claude / "hooks" / "agam-watchdog-inner.py",
        claude / "hooks" / "graph-recall.py",
        claude / "hooks" / "graph-update.py",
        claude / "hooks" / "session-close-hook.py",
        claude / "hooks" / "lesson-activate.py",
        claude / "hooks" / "lesson-activate-post.py",
    ]
    cursor_hook_files = [
        cursor / "hooks" / "cursor_stop.py",
        cursor / "hooks" / "cursor_session_end.py",
    ]
    codex_hook_files = [
        codex / "hooks" / "agam" / "graph_recall.py",
        codex / "hooks" / "agam" / "scope_guard.py",
        codex / "hooks" / "agam" / "codex_stop.py",
        codex / "hooks" / "agam" / "lesson_activate.py",
        codex / "hooks" / "agam" / "lesson_activate_post.py",
    ]
    tools_dir = claude / "tools" / "agam"
    cursor_tools_dir = cursor / "tools" / "agam"
    codex_tools_dir = codex / "tools" / "agam"
    agam_dir = claude / "agam"
    kg_dir = claude / "knowledge"
    shared_data_dirs = [
        home / ".agam",
        claude / "cursor-agam",
    ]
    settings_path = claude / "settings.json"
    cursor_hooks_path = cursor / "hooks.json"
    codex_hooks_path = codex / "hooks.json"
    plist_path = home / "Library" / "LaunchAgents" / "com.agam.watchdog.plist"

    installed = _detect_uninstall_targets(
        home=home,
        claude=claude,
        claude_hook_files=hook_files,
        cursor_hook_files=cursor_hook_files,
        codex_hook_files=codex_hook_files,
    )
    targets = _resolve_uninstall_targets(args, installed=installed)
    target_set = set(targets)
    installed_set = set(installed)
    remaining_after = installed_set - target_set
    remove_shared = bool(target_set & installed_set) and not remaining_after

    plan: list[tuple[str, Path]] = []
    if "claude" in target_set:
        if not args.purge:
            # Soft uninstall: rename legacy Claude data dirs.
            if agam_dir.exists():
                plan.append(("move", agam_dir))
            if kg_dir.exists():
                plan.append(("move", kg_dir))
        else:
            if agam_dir.exists():
                plan.append(("delete", agam_dir))
            if kg_dir.exists():
                plan.append(("delete", kg_dir))
        for h in hook_files:
            if h.exists():
                plan.append(("delete", h))
        if tools_dir.exists():
            plan.append(("delete", tools_dir))
        if _file_mentions_any(
            settings_path,
            (
                "graph_recall",
                "graph_update",
                "session_close",
                "lesson_activate",
                "agam_watchdog",
                "AGAM_DATA_HOME",
                "AGAM_KG_PATH",
                "AGAM_USER_ENTITY",
            ),
        ):
            plan.append(("clean-settings", settings_path))
    if "cursor" in target_set:
        for h in cursor_hook_files:
            if h.exists():
                plan.append(("delete", h))
        if cursor_tools_dir.exists():
            plan.append(("delete", cursor_tools_dir))
        if _file_mentions_any(
            cursor_hooks_path,
            ("cursor_stop.py", "cursor_session_end.py", "/tools/agam/"),
        ):
            plan.append(("clean-cursor-hooks", cursor_hooks_path))
    if "codex" in target_set:
        from .codex_permissions_merger import PermissionProfileError, remove_permission_profiles

        config = codex / "config.toml"
        try:
            if remove_permission_profiles(config, dry_run=True):
                plan.insert(0, ("clean-codex-permissions", config))
        except PermissionProfileError as error:
            print(f"[agam uninstall] {error.code}", file=sys.stderr)
            return 1
        for h in codex_hook_files:
            if h.exists():
                plan.append(("delete", h))
        if codex_tools_dir.exists():
            plan.append(("delete", codex_tools_dir))
        if _file_mentions_any(
            codex_hooks_path,
            tuple(str(path) for path in codex_hook_files),
        ):
            plan.append(("clean-codex-hooks", codex_hooks_path))
    remove_systemd = False
    if remove_shared and sys.platform == "linux":
        from agam import linux_watchdog

        remove_systemd = linux_watchdog.installed(home)
    if remove_shared:
        for data_dir in shared_data_dirs:
            if not data_dir.exists():
                continue
            plan.append(("delete" if args.purge else "move", data_dir))
    if remove_shared and plist_path.exists():
        plan.append(("delete-plist", plist_path))

    if not plan and not remove_systemd:
        print("[agam uninstall] nothing to remove. Agam isn't installed here.")
        return 0

    if not args.confirm:
        print("[agam uninstall] DRY RUN. Would do:")
        if remove_systemd:
            print(f"  stop and remove Agam user timer and service: {linux_watchdog.unit_dir(home)}")
        for action, p in plan:
            verb = {
                "move": "move to .uninstalled-<ts>/",
                "delete": "delete",
                "delete-plist": "unload + delete launchd plist",
                "clean-settings": "remove Agam hook entries from settings.json",
                "clean-cursor-hooks": "remove Agam hook entries from hooks.json",
                "clean-codex-hooks": "remove Agam hook entries from hooks.json",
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
            elif action == "clean-settings":
                settings = _json.loads(p.read_text(encoding="utf-8"))
                hooks = settings.get("hooks", {})
                if isinstance(hooks, dict):
                    for event, entries in list(hooks.items()):
                        if not isinstance(entries, list):
                            continue
                        kept = []
                        for entry in entries:
                            if not isinstance(entry, dict):
                                kept.append(entry)
                                continue
                            inner = entry.get("hooks", [])
                            if not isinstance(inner, list):
                                kept.append(entry)
                                continue
                            kept_inner = [
                                ih for ih in inner
                                if not (
                                    isinstance(ih, dict)
                                    and isinstance(ih.get("command"), str)
                                    and any(
                                        marker in ih["command"]
                                        for marker in (
                                            "graph_recall", "graph_update",
                                            "session_close", "lesson_activate",
                                            "agam_watchdog",
                                            "graph-recall", "graph-update",
                                            "session-close", "lesson-activate",
                                            "agam-watchdog",
                                        )
                                    )
                                )
                            ]
                            if kept_inner:
                                new_entry = dict(entry)
                                new_entry["hooks"] = kept_inner
                                kept.append(new_entry)
                        if kept:
                            hooks[event] = kept
                        else:
                            del hooks[event]
                    # Also remove Agam-owned env vars.
                    env_block = settings.get("env", {})
                    if isinstance(env_block, dict):
                        for key in (
                            "AGAM_DATA_HOME",
                            "AGAM_HOME",
                            "AGAM_KG_PATH",
                            "AGAM_TOOLS_DIR",
                            "AGAM_HOOKS_DIR",
                            "AGAM_USER_ENTITY",
                        ):
                            env_block.pop(key, None)
                # Atomic write.
                import tempfile as _tf
                fd, tmpname = _tf.mkstemp(
                    prefix=".settings-uninstall-",
                    suffix=".json.tmp",
                    dir=str(p.parent),
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump(settings, f, indent=2, ensure_ascii=False)
                    f.write("\n")
                os.replace(tmpname, p)
                print(f"[agam uninstall] cleaned: {p}")
            elif action == "clean-codex-hooks":
                settings = _json.loads(p.read_text(encoding="utf-8"))
                hooks = settings.get("hooks", {})
                if isinstance(hooks, dict):
                    for event, entries in list(hooks.items()):
                        if not isinstance(entries, list):
                            continue
                        kept_blocks = []
                        for entry in entries:
                            if not isinstance(entry, dict):
                                kept_blocks.append(entry)
                                continue
                            inner = entry.get("hooks")
                            if not isinstance(inner, list):
                                kept_blocks.append(entry)
                                continue
                            kept_inner = [
                                item
                                for item in inner
                                if not (
                                    isinstance(item, dict)
                                    and isinstance(item.get("command"), str)
                                    and any(
                                        str(path) in item["command"]
                                        for path in codex_hook_files
                                    )
                                )
                            ]
                            if kept_inner:
                                new_entry = dict(entry)
                                new_entry["hooks"] = kept_inner
                                kept_blocks.append(new_entry)
                        if kept_blocks:
                            hooks[event] = kept_blocks
                        else:
                            del hooks[event]
                import tempfile as _tf
                fd, tmpname = _tf.mkstemp(
                    prefix=".hooks-uninstall-",
                    suffix=".json.tmp",
                    dir=str(p.parent),
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump(settings, f, indent=2, ensure_ascii=False)
                    f.write("\n")
                os.replace(tmpname, p)
                print(f"[agam uninstall] cleaned: {p}")
            elif action == "clean-cursor-hooks":
                settings = _json.loads(p.read_text(encoding="utf-8"))
                hooks = settings.get("hooks", {})
                if isinstance(hooks, dict):
                    for event, entries in list(hooks.items()):
                        if not isinstance(entries, list):
                            continue
                        kept = [
                            entry for entry in entries
                            if not (
                                isinstance(entry, dict)
                                and isinstance(entry.get("command"), str)
                                and any(
                                    marker in entry["command"]
                                    for marker in (
                                        "cursor_stop.py",
                                        "cursor_session_end.py",
                                        "/tools/agam/",
                                    )
                                )
                            )
                        ]
                        if kept:
                            hooks[event] = kept
                        else:
                            del hooks[event]
                env_block = settings.get("env", {})
                if isinstance(env_block, dict):
                    for key in ("AGAM_DATA_HOME", "AGAM_KG_PATH", "AGAM_TOOLS_DIR"):
                        env_block.pop(key, None)
                # Atomic write.
                import tempfile as _tf
                fd, tmpname = _tf.mkstemp(
                    prefix=".hooks-uninstall-",
                    suffix=".json.tmp",
                    dir=str(p.parent),
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump(settings, f, indent=2, ensure_ascii=False)
                    f.write("\n")
                os.replace(tmpname, p)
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

    if args.purge:
        print("[agam uninstall] done. Data permanently deleted.")
    else:
        print(
            f"[agam uninstall] done. Data preserved as .uninstalled-{timestamp}. "
            f"Re-run with --purge to delete permanently."
        )
    return 0
