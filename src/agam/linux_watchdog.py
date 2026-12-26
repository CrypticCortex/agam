"""Agam's per-user Linux watchdog. Rendering files never contacts systemd."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile


SERVICE = "agam-watchdog.service"
TIMER = "agam-watchdog.timer"
ENABLE = f"systemctl --user daemon-reload && systemctl --user enable --now {TIMER}"
_MARKER = "# Managed by Agam\n"
_NOTIFY = "[Unit]\nOnFailure=agent-notify-fail@%n.service\n"


def _local_session(home: Path) -> bool:
    # systemctl --user talks to the UID's real session even with a fake HOME.
    try:
        login_home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:  # Some containers run as a UID without a passwd entry.
        return False
    return sys.platform == "linux" and home.resolve() == Path(login_home).resolve()


def unit_dir(home: Path) -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute() or not (
        _local_session(home) or config.resolve().is_relative_to(home.resolve())
    ):
        config = home / ".config"
    return config / "systemd" / "user"


def _managed(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(len(_MARKER)) == _MARKER.encode()


def _write(path: Path, text: str) -> None:
    _check_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text.encode())
            stream.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _environment(home: Path, pin: str, cli_path: str) -> dict[str, str]:
    root = home / ".agam"
    # Include the runtime for npm shims without copying the whole login PATH.
    bins = [str(home / ".local/bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    for tool in ("node", "uv"):
        found = shutil.which(tool)
        if found and Path(found).is_absolute():
            bins.insert(0, str(Path(found).parent))
    return {
        "PATH": ":".join(dict.fromkeys(bins)),
        "AGAM_HOME": str(root),
        "AGAM_DATA_HOME": str(root),
        "AGAM_TOOLS_DIR": str(root / "tools" / "agam"),
        "AGAM_HOOKS_DIR": str(root / "hooks"),
        "AGAM_PROMPTS_DIR": str(root / "prompts"),
        "AGAM_WORK_LOG": str(root / "work-log.md"),
        "AGAM_KG_PATH": str(root / "knowledge" / "graph.db"),
        "AGAM_LLM_CLI_PIN": pin,
        "AGAM_LLM_CLI_PATH": cli_path,
    }


def _env_text(values: dict[str, str]) -> str:
    # EnvironmentFile double quoting and JSON agree for printable strings.
    # Never source this file in a shell.
    if any(any(ord(c) < 32 for c in value) for value in values.values()):
        raise ValueError("control character in watchdog path")
    return _MARKER + "".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}\n"
        for key, value in values.items()
    )


def configured_cli(home: Path) -> tuple[str, str]:
    path = home / ".agam" / "watchdog.env"
    if not _managed(path):
        return "", ""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key in ("AGAM_LLM_CLI_PIN", "AGAM_LLM_CLI_PATH"):
            parsed = json.loads(value)
            if not isinstance(parsed, str):
                raise ValueError("invalid watchdog CLI setting")
            values[key] = parsed
    return values.get("AGAM_LLM_CLI_PIN", ""), values.get("AGAM_LLM_CLI_PATH", "")


def _check_destination(path: Path) -> None:
    if (
        path.parent.is_symlink()
        or path.is_symlink()
        or (path.exists() and not _managed(path))
    ):
        raise OSError(f"refusing to overwrite unmanaged watchdog file: {path}")


def prepare(home: Path, templates: Path, pin: str, cli_path: str) -> dict[Path, str]:
    """Check for collisions before any agent configuration is modified."""
    folder = unit_dir(home)
    files = {
        home / ".agam" / "watchdog.env": _env_text(_environment(home, pin, cli_path)),
        folder / SERVICE: (templates / SERVICE).read_text(encoding="utf-8"),
        folder / TIMER: (templates / TIMER).read_text(encoding="utf-8"),
    }
    # Integrate with the host's optional failure/recovery notifier when present.
    if (folder / "agent-notify-fail@.service").is_file() and os.access(
        home / ".local/bin/agent-notify", os.X_OK
    ):
        for unit in (SERVICE, TIMER):
            dropin = folder / f"{unit}.d" / "90-notify.conf"
            if not dropin.exists() and not dropin.is_symlink():
                files[dropin] = _MARKER + _NOTIFY
                if unit == SERVICE:
                    files[dropin] += (
                        "[Service]\nExecStartPost=-%h/.local/bin/agent-notify unit-ok %n\n"
                    )
    for path in files:
        _check_destination(path)
    return files


def install(files: dict[Path, str]) -> None:
    for path, text in files.items():
        _write(path, text)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(f"systemctl --user unavailable: {exc}") from exc


def _require(*args: str) -> None:
    result = _systemctl(*args)
    if result.returncode:
        raise OSError(
            result.stderr.strip() or f"systemctl --user {' '.join(args)} failed"
        )


def enable(home: Path) -> None:
    if not _local_session(home):
        raise OSError("staged home, leaving the user manager untouched")
    _require("daemon-reload")
    _require("enable", "--now", TIMER)


def installed(home: Path) -> bool:
    folder = unit_dir(home)
    return any(_managed(folder / name) for name in (SERVICE, TIMER))


def health(home: Path) -> tuple[bool | None, str]:
    folder = unit_dir(home)
    if not installed(home):
        return None, "timer not installed"
    if not all(_managed(folder / name) for name in (SERVICE, TIMER)) or not _managed(
        home / ".agam" / "watchdog.env"
    ):
        return False, "incomplete watchdog installation, rerun agam init"
    if not _local_session(home):
        return None, "staged installation"
    try:
        _require("show", "--property=Version")
        if _systemctl("is-failed", "--quiet", SERVICE).returncode == 0:
            return False, f"service failed, see journalctl --user -u {SERVICE}"
        for state in ("enabled", "active"):
            if _systemctl(f"is-{state}", "--quiet", TIMER).returncode:
                return False, f"{TIMER} is not {state}"
        return True, f"{TIMER} enabled and active"
    except OSError as exc:
        return None, str(exc)


def uninstall(home: Path) -> None:
    """Stop owned jobs before removing any shared state. Leave user drop-ins."""
    folder = unit_dir(home)
    timer, service = folder / TIMER, folder / SERVICE
    online = False
    if _local_session(home):
        try:
            _require("show", "--property=Version")
            online = True
        except OSError:
            # An installation staged without a bus has never enabled the timer.
            if (folder / "timers.target.wants" / TIMER).is_symlink() or (
                home / ".agam" / ".watchdog.lock"
            ).exists():
                raise
    if online:
        if _managed(timer):
            _require("disable", "--now", TIMER)
        if _managed(service):
            _require("stop", SERVICE)
    for unit in (timer, service):
        dropin = folder / f"{unit.name}.d" / "90-notify.conf"
        if not dropin.parent.is_symlink() and _managed(dropin):
            dropin.unlink()
        if _managed(unit):
            unit.unlink()
    if online:
        _require("daemon-reload")


def run_once(home: Path) -> int:
    """Drain one batch in the foreground, including on non-systemd hosts."""
    shell = home / ".agam" / "hooks" / "agam_watchdog.sh"
    if not shell.is_file():
        raise OSError("watchdog missing, run agam init")
    # A new explicit pin must never be combined with a different saved binary.
    override = os.environ.get("AGAM_LLM_CLI_PIN") or os.environ.get("AGAM_LLM_CLI_PATH")
    pin, path = ("", "") if override else configured_cli(home)
    values = _environment(home, pin, path)
    values.pop("PATH")  # Keep the interactive shell's executable search path.
    return subprocess.run(
        ["/bin/bash", str(shell)], env={**values, **os.environ}, cwd=home
    ).returncode
