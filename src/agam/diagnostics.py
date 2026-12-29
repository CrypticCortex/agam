"""Agam installation, knowledge and watchdog health checks."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from .cli_common import _file_mentions_any, _home, _hook_commands
from .vault_cli import _agent_wiring_configured, _wire_report


_OK = "[OK]"
_WARN = "[WARN]"
_FAIL = "[FAIL]"


def _check(label: str, ok: bool | None, detail: str = "", fix: str = "") -> bool:
    """Print a doctor-style check line. Returns True if the check passed.

    ``ok=None`` -> warn (not an outright failure, but worth surfacing).
    The ``fix`` string is shown on the next line when ok is False/None
    so users have an actionable command to copy.
    """
    if ok is True:
        tag = _OK
    elif ok is None:
        tag = _WARN
    else:
        tag = _FAIL
    line = f"{tag:6} {label}"
    if detail:
        line += f" -- {detail}"
    print(line)
    if ok is not True and fix:
        print(f"       fix: {fix}")
    return ok is True


def _configured_watchdog_cli(home: Path) -> tuple[str, str] | None:
    """Return a valid absolute host CLI configured for the watchdog.

    Interactive shells and scheduled jobs commonly have different PATH values.
    Check explicit overrides first, then the installed scheduler configuration.
    """
    import plistlib

    supported = {"claude", "cursor-agent", "codex"}
    candidates: list[tuple[str, str]] = [
        (
            os.environ.get("AGAM_LLM_CLI_PIN", "").strip(),
            os.environ.get("AGAM_LLM_CLI_PATH", "").strip(),
        )
    ]
    if sys.platform == "linux":
        from agam import linux_watchdog

        try:
            candidates.append(linux_watchdog.configured_cli(home))
        except (OSError, ValueError):
            pass
    plist_path = (
        home / "Library" / "LaunchAgents" / "com.agam.watchdog.plist"
    )
    if plist_path.exists():
        try:
            plist = plistlib.loads(plist_path.read_bytes())
            env = plist.get("EnvironmentVariables", {})
            if isinstance(env, dict):
                candidates.append(
                    (
                        str(env.get("AGAM_LLM_CLI_PIN", "")).strip(),
                        str(env.get("AGAM_LLM_CLI_PATH", "")).strip(),
                    )
                )
        except (OSError, plistlib.InvalidFileException, TypeError, ValueError):
            pass

    for pin, raw_path in candidates:
        if not raw_path:
            continue
        path = Path(raw_path).expanduser()
        cli = pin or path.name
        if (
            cli in supported
            and path.is_absolute()
            and path.is_file()
            and os.access(path, os.X_OK)
        ):
            return cli, str(path)
    return None


def _cmd_doctor(_args: argparse.Namespace) -> int:
    """Run a battery of checks that diagnose common install failures.

    Returns 0 if every check passes, 1 if any FAIL is hit. WARNs do not
    fail the exit code -- they exist for things like "no claude-code
    container running" which is fine for users on host-mode Claude Code.
    """
    import platform
    import subprocess
    from agam import paths as agam_paths

    home = _home()
    fails = 0

    # 1. Identity files
    agam_dir = agam_paths.identity_dir()
    for f in ("AGAM.md", "THISAI.md", "MUGAM.md", "config.yaml"):
        if not _check(
            f"identity file: {f}",
            (agam_dir / f).exists(),
            detail=str(agam_dir / f),
            fix="agam init",
        ):
            fails += 1

    # 2. KG present + readable
    kg_path = agam_paths.kg_path()
    scoped_policy = agam_paths.scope_config_path()
    if scoped_policy.exists() or scoped_policy.is_symlink():
        _check(
            "legacy KG sealed",
            True if kg_path.exists() else None,
            detail=(
                "retained without inspection"
                if kg_path.exists()
                else "not present; scoped activation remains fail-closed"
            ),
        )
    else:
        kg_ok = False
        kg_count = 0
        if kg_path.exists():
            try:
                import sqlite3 as _sql
                conn = _sql.connect(str(kg_path), timeout=2)
                kg_count = conn.execute(
                    "SELECT COUNT(*) FROM entities"
                ).fetchone()[0]
                conn.close()
                kg_ok = True
            except Exception as exc:  # noqa: BLE001
                _check("KG readable", False, str(exc), "Check file permissions and restore a known-good backup if needed.")
                fails += 1
        if kg_ok:
            _check(
                "KG readable",
                True,
                detail=f"{kg_count} entities at {kg_path}",
            )
            if kg_count == 0:
                _check(
                    "KG populated",
                    None,
                    "graph is empty -- recall hook will have nothing to inject",
                    fix=(
                        "agam bootstrap --projects "
                        f"{home / '.claude' / 'projects'}"
                    ),
                )
        elif not kg_path.exists():
            _check("KG file present", False, str(kg_path), "agam init")
            fails += 1

    # 3. At least one selected agent has complete Agam hook wiring. Claude and
    # Codex use nested command handlers; Cursor uses flat command entries, so
    # the collector accepts both without assuming one provider's schema.
    hook_specs = (
        (
            "Claude",
            home / ".claude" / "settings.json",
            home / ".claude" / "hooks",
            ("graph_recall.py", "graph_update.py", "session_close.py"),
        ),
        (
            "Cursor",
            home / ".cursor" / "hooks.json",
            home / ".cursor" / "hooks",
            ("cursor_stop.py", "cursor_session_end.py"),
        ),
        (
            "Codex",
            home / ".codex" / "hooks.json",
            home / ".codex" / "hooks" / "agam",
            ("graph_recall.py", "scope_guard.py"),
        ),
    )
    wired_agents = 0
    for agent_name, config_path, hooks_dir, required_files in hook_specs:
        owned_files = tuple(hooks_dir / name for name in required_files)
        config_mentions_agam = _file_mentions_any(
            config_path,
            tuple(str(path) for path in owned_files),
        )
        if not config_mentions_agam and not any(path.exists() for path in owned_files):
            continue
        wired_agents += 1
        if not config_path.exists():
            _check(
                f"{agent_name} hook config present",
                False,
                str(config_path),
                f"agam init --target {agent_name.lower()}",
            )
            fails += 1
            continue
        try:
            commands = _hook_commands(config_path)
        except Exception as exc:  # noqa: BLE001 -- doctor reports parse errors
            _check(
                f"{agent_name} hook config parseable",
                False,
                str(exc),
                f"inspect {config_path}",
            )
            fails += 1
            continue
        missing = [
            name
            for name, path in zip(required_files, owned_files)
            if not path.exists() or not any(str(path) in command for command in commands)
        ]
        if missing:
            _check(
                f"{agent_name} Agam hooks registered",
                False,
                detail=f"missing: {', '.join(missing)}",
                fix=f"agam init --target {agent_name.lower()}",
            )
            fails += 1
        else:
            _check(
                f"{agent_name} Agam hooks registered",
                True,
                detail=f"{len(required_files)} managed hooks at {hooks_dir}",
            )
    if wired_agents == 0:
        _check(
            "agent hook wiring present",
            False,
            "no Agam-managed Claude, Cursor, or Codex hooks detected",
            "agam init",
        )
        fails += 1

    if _agent_wiring_configured("codex", home):
        codex = _wire_report("codex")
        if codex["recall-enabled"]:
            _check(
                "Codex scoped recall",
                True,
                detail="configured, verify hook trust with /hooks",
            )
            if platform.system() == "Linux":
                _check(
                    "Codex sandbox vault access",
                    None,
                    detail="Linux may deny read access to selected vaults",
                    fix="see https://github.com/openai/codex/issues/54565",
                )
        else:
            _check(
                "Codex scoped recall",
                None,
                detail="disabled: no valid scoped activation; hook review required",
                fix="materialize scoped knowledge, then review hooks with /hooks",
            )

    # 4. Supported host CLIs. Authentication is intentionally left to the
    # selected CLI; this check only establishes launch-time reachability.
    host_clis = {
        "claude": shutil.which("claude"),
        "cursor-agent": shutil.which("cursor-agent"),
        "codex": shutil.which("codex"),
    }
    reachable = {name: path for name, path in host_clis.items() if path}
    configured_cli = _configured_watchdog_cli(home)
    watchdog_clis = dict(reachable)
    if configured_cli is not None:
        cli_name, cli_path = configured_cli
        watchdog_clis.setdefault(cli_name, cli_path)
    if watchdog_clis:
        _check(
            "supported watchdog agent CLI reachable",
            True,
            detail=", ".join(
                f"{name}={path}" for name, path in watchdog_clis.items()
            ),
        )
    else:
        _check(
            "supported watchdog agent CLI reachable",
            None,
            "none found on PATH or through the configured watchdog path",
            "install a supported CLI or start a Claude Code container",
        )

    # 5. Claude container/host probes plus the agent-neutral watchdog paths.
    try:
        from agam.invoker import probe_all
        invoker_results = probe_all()
    except Exception as exc:  # noqa: BLE001
        invoker_results = []
        _check("Invoker cascade", False, str(exc), "report this as a bug")
        fails += 1
    claude_invoker_ok = any(r.ok for _, r in invoker_results)
    for inv, r in invoker_results:
        if r.ok:
            _check(f"invoker: {inv.name}", True, detail=r.detail)
        else:
            # WARN per invoker -- only the absence of EVERY invoker is a FAIL.
            _check(f"invoker: {inv.name}", None, detail=r.detail)
    watchdog_ok = claude_invoker_ok or bool(watchdog_clis)
    if not watchdog_ok:
        _check(
            "at least one watchdog invoker healthy",
            False,
            detail="background auto-learning will not run",
            fix="install claude, cursor-agent, or codex; or start a Claude Code container",
        )
        fails += 1
    elif not (host_clis["claude"] or claude_invoker_ok):
        _check(
            "historical Claude transcript bootstrap available",
            None,
            "Codex/Cursor can run ongoing enrichment, but bootstrap still requires Claude",
        )

    # 6. Background scheduling
    if platform.system() == "Darwin":
        plist_name = "com.agam.watchdog"
        plist_path = home / "Library" / "LaunchAgents" / f"{plist_name}.plist"
        if plist_path.exists():
            uid = os.getuid()
            proc = subprocess.run(
                ["launchctl", "print", f"gui/{uid}/{plist_name}"],
                capture_output=True,
                text=True,
            )
            loaded = proc.returncode == 0
            if loaded:
                _check("launchd watchdog loaded", True, detail=plist_name)
            else:
                _check(
                    "launchd watchdog loaded",
                    False,
                    detail="plist exists but is not loaded",
                    fix=f"launchctl bootstrap gui/{uid} {plist_path}",
                )
                fails += 1
        else:
            _check(
                "launchd watchdog plist installed",
                None,
                detail="not installed (only relevant if you want background sync)",
                fix="agam init (with platform=mac)",
            )
    elif platform.system() == "Linux":
        from agam import linux_watchdog

        healthy, detail = linux_watchdog.health(home)
        _check(
            "systemd user watchdog", healthy, detail,
            fix=f"{linux_watchdog.ENABLE} or run one batch with uv run agam watchdog",
        )
        if healthy is False:
            fails += 1

    from agam.web import service as ui_service

    if ui_service.installed(home):
        answers = ui_service.responding()
        if not answers and not ui_service.is_login_home(home):
            answers = None  # init never starts services for a staged home
        _check(
            "web UI", answers, detail=ui_service.url(),
            fix=(
                "uv run agam init; if it still fails, another program may use port "
                f"{ui_service.port()} (macOS log: ~/.agam/logs/ui.stderr.log, "
                f"Linux log: journalctl --user -u {ui_service.UNIT})"
            ),
        )
        if answers is False:
            fails += 1

    print("")
    if fails:
        print(f"{fails} check(s) failed. Address the fix lines above.")
        return 1
    print("All checks passed.")
    return 0
