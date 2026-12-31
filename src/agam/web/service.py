"""Install the web UI as a per-user service (launchd or systemd)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from agam import linux_watchdog

DEFAULT_PORT = 24260
LABEL = "com.agam.ui"
UNIT = "agam-ui.service"


def port() -> int:
    raw = os.environ.get("AGAM_UI_PORT", "")
    return int(raw) if raw.isdigit() and 1024 <= int(raw) <= 65535 else DEFAULT_PORT


def url() -> str:
    return f"http://127.0.0.1:{port()}"


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def unit_path(home: Path) -> Path:
    return linux_watchdog.unit_dir(home) / UNIT


def is_login_home(home: Path) -> bool:
    """A staged or test home must never control the user's real services."""
    try:
        return home.resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError):
        return False


def _copy_package(home: Path) -> Path:
    """Copy the package so the service survives a moved or deleted checkout."""
    root = home / ".agam" / "ui"
    root.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1]
    target = root / "lib"
    if source.is_relative_to(target.resolve()):
        return target
    staged = Path(tempfile.mkdtemp(prefix=".lib-", dir=root))
    try:
        shutil.copytree(
            source, staged / "agam", ignore=shutil.ignore_patterns("__pycache__")
        )
        staged.chmod(0o755)
        if target.exists():
            shutil.rmtree(target)
        staged.replace(target)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return target


def _environment(home: Path, library: Path) -> dict[str, str]:
    root = home / ".agam"
    environment = {
        "HOME": str(home),
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONPATH": str(library),
        "PYTHONDONTWRITEBYTECODE": "1",
        "AGAM_HOME": str(root),
        "AGAM_DATA_HOME": str(root),
        "AGAM_KG_PATH": str(root / "knowledge" / "graph.db"),
        "AGAM_WORK_LOG": str(root / "work-log.md"),
        "AGAM_UI_PORT": str(port()),
    }
    history = {key: os.getenv("AGAM_HISTORY_" + key, "") for key in ("AGENT", "ROOT", "CWD")}
    if (history["AGENT"] in ("claude", "codex", "cursor")
            and all(os.path.isabs(history[key]) and history[key].isprintable() for key in ("ROOT", "CWD"))):
        environment.update({"AGAM_HISTORY_" + key: value for key, value in history.items()})
    return environment


def _unit_quote(value: str) -> str:
    if any(ord(char) < 32 for char in value):
        raise ValueError("control character in service path")
    return json.dumps(value, ensure_ascii=False).replace("%", "%%")


def _managed_plist(home: Path) -> bool:
    path = plist_path(home)
    if path.is_symlink() or not path.is_file():
        return False
    try:
        job = plistlib.loads(path.read_bytes())
        return (
            job.get("Label") == LABEL
            and job["ProgramArguments"][1:] == ["-P", "-m", "agam.web"]
            and job["EnvironmentVariables"]["PYTHONPATH"] == str(home / ".agam" / "ui" / "lib")
        )
    except (OSError, ValueError, AttributeError, KeyError, TypeError, plistlib.InvalidFileException):
        return False


def install(home: Path, platform: str) -> Path | None:
    """Write service files. This never contacts launchd or systemd."""
    if platform not in {"mac", "linux"}:
        return None
    if platform == "linux":
        linux_watchdog._check_destination(unit_path(home))
    elif os.path.lexists(plist_path(home)) and not _managed_plist(home):
        raise OSError("refusing to replace an unmanaged launch agent")
    library = _copy_package(home)
    # The base interpreter outlives the virtual environment that runs init.
    command = [getattr(sys, "_base_executable", None) or sys.executable]
    # -P: a user's ~/queue.py must not replace a standard module.
    command += ["-P", "-m", "agam.web"]
    environment = _environment(home, library)
    if platform == "linux":
        path = unit_path(home)
        lines = [linux_watchdog._MARKER.rstrip("\n"), "[Unit]", "Description=Agam web UI"]
        lines += ["StartLimitIntervalSec=0", "", "[Service]"]
        lines += [
            "Environment=" + _unit_quote(f"{name}={value}")
            for name, value in environment.items()
        ]
        lines.append(
            "ExecStart=" + " ".join(_unit_quote(part).replace("$", "$$") for part in command)
        )
        lines += ["Restart=always", "RestartSec=30", "UMask=0077", ""]
        lines += ["[Install]", "WantedBy=default.target", ""]
        linux_watchdog._write(path, "\n".join(lines))
        return path
    path = plist_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    logs = home / ".agam" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            plistlib.dump(
                {
                    "Label": LABEL,
                    "ProgramArguments": command,
                    "EnvironmentVariables": environment,
                    "RunAtLoad": True,
                    "KeepAlive": True,
                    "ThrottleInterval": 30,
                    "ProcessType": "Background",
                    "StandardOutPath": "/dev/null",
                    "StandardErrorPath": str(logs / "ui.stderr.log"),
                },
                stream,
            )
            stream.flush()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
    return path


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["launchctl", *args], capture_output=True, text=True, timeout=15
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"launchctl {args[0]} timed out") from exc


def enable(home: Path) -> None:
    """Start the service, replacing a running copy so new code is loaded."""
    if not is_login_home(home):
        raise OSError("staged home, leaving user services untouched")
    if sys.platform == "linux":
        linux_watchdog._require("daemon-reload")
        linux_watchdog._require("enable", UNIT)
        linux_watchdog._require("restart", UNIT)
    else:
        domain = f"gui/{os.getuid()}"
        _launchctl("bootout", f"{domain}/{LABEL}")
        # bootout returns before launchd has finished removing the old job.
        for _ in range(20):
            result = _launchctl("bootstrap", domain, str(plist_path(home)))
            if result.returncode == 0:
                break
            time.sleep(0.25)
        else:
            raise OSError((result.stderr or result.stdout).strip() or "launchctl failed")
    for _ in range(40):
        if responding():
            return
        time.sleep(0.25)
    raise OSError(f"the service started but {url()} does not answer")


def instance_id() -> str | None:
    """The public challenge changes whenever the user service restarts."""
    try:
        with build_opener(ProxyHandler({})).open(url() + "/api/ping", timeout=2) as reply:
            info = json.load(reply)
        if isinstance(info, dict) and info.get("app") == "agam":
            value = info.get("instance")
            if isinstance(value, str) and len(value) == 32 and value.isascii() and value.isalnum():
                return value
    except (OSError, URLError, ValueError):
        pass
    return None


def responding() -> bool:
    return instance_id() is not None


def can_run(home: Path) -> bool:
    """False where init could not start a service, such as in most containers."""
    if not is_login_home(home):
        return False
    if sys.platform != "linux":
        return True
    try:
        linux_watchdog._require("show", "--property=Version")
    except OSError:
        return False
    return True


def installed(home: Path) -> bool:
    return _managed_plist(home) or linux_watchdog._managed(unit_path(home))


def uninstall(home: Path) -> None:
    plist = plist_path(home)
    if _managed_plist(home):
        if sys.platform == "darwin" and is_login_home(home):
            _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        plist.unlink()
    unit = unit_path(home)
    if linux_watchdog._managed(unit):
        online = sys.platform == "linux" and is_login_home(home)
        if online:
            try:
                linux_watchdog._require("show", "--property=Version")
            except OSError:
                online = False
        if online:
            linux_watchdog._require("disable", "--now", UNIT)
        else:
            link = unit.parent / "default.target.wants" / UNIT
            if link.is_symlink():
                link.unlink()
        unit.unlink()
        if online:
            linux_watchdog._require("daemon-reload")
