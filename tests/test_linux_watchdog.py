"""Linux installation, scheduled and manual drains, and last-agent removal."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from agam import cli, diagnostics, installer, linux_watchdog as jobs


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home with spaces"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("agam.invoker.probe_all", lambda: [])
    # No test can call the host user bus, even when simulating a live session.
    monkeypatch.setattr(jobs, "_systemctl", lambda *args: pytest.fail(str(args)))
    binary = path / "app %u" / "codex"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\nexit 93\n")
    binary.chmod(0o700)
    monkeypatch.setenv("AGAM_LLM_CLI_PIN", "codex")
    monkeypatch.setenv("AGAM_LLM_CLI_PATH", str(binary))
    return path


def install(home: Path, *targets):
    return installer.run_install(
        {
            "name": "Tester",
            "primary-goal": "shared memory",
            "projects-dir": str(home / "coding"),
            "platform": "linux",
            "bootstrap-now": False,
        },
        targets=list(targets) or ["codex"],
        home=home,
    )


@pytest.fixture
def manager(monkeypatch):
    calls = []

    def systemctl(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, int(args[0] == "is-failed"), "", "")

    monkeypatch.setattr(jobs, "_local_session", lambda home: True)
    monkeypatch.setattr(jobs, "_systemctl", systemctl)
    return calls


def test_install_is_repeatable_and_uses_shared_paths(home, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "custom"))
    monkeypatch.setenv("UNRELATED_TOKEN", "not-a-service-variable")
    result = install(home)
    assert result.wrote_systemd and not result.wrote_plist
    folder = home / "custom/systemd/user"
    assert "OnUnitInactiveSec=5min" in (folder / jobs.TIMER).read_text()
    assert (
        "EnvironmentFile=%h/.agam/watchdog.env" in (folder / jobs.SERVICE).read_text()
    )
    root = home / ".agam"
    assert not (home / "Library").exists()
    config = root / "watchdog.env"
    initial = config.read_bytes()
    assert config.stat().st_mode & 0o777 == 0o600
    assert b"UNRELATED_TOKEN" not in initial
    assert f'AGAM_KG_PATH="{root}/knowledge/graph.db"' in config.read_text()
    (root / "AGAM.md").write_text("preserve")
    install(home)
    assert config.read_bytes() == initial
    assert (root / "AGAM.md").read_text() == "preserve"
    monkeypatch.delenv("AGAM_LLM_CLI_PATH")
    monkeypatch.delenv("AGAM_LLM_CLI_PIN")
    assert diagnostics._configured_watchdog_cli(home) == ("codex", str(home / "app %u/codex"))


@pytest.mark.parametrize("link", [False, True])
def test_does_not_overwrite_unmanaged_timer(home, link):
    folder = jobs.unit_dir(home)
    folder.mkdir(parents=True)
    timer = folder / jobs.TIMER
    if link:
        timer.symlink_to(home / "unrelated")
    timer.write_text("owner")
    with pytest.raises(OSError, match="unmanaged"):
        install(home)
    assert timer.read_text() == "owner"
    assert not (folder / jobs.SERVICE).exists()
    assert not (home / ".codex").exists()
    assert not (home / ".agam").exists()


def test_init_and_doctor_with_user_manager(home, manager, capsys, monkeypatch):
    answers = home / "answers.yaml"
    answers.write_text(
        "name: Tester\nprimary-goal: linux\nprojects-dir: projects\n"
        "platform: linux\nbootstrap-now: false\n"
    )
    assert cli.main(["init", "--answers", str(answers), "--target", "codex"]) == 0
    assert manager == [("daemon-reload",), ("enable", "--now", jobs.TIMER)]
    assert cli.main(["doctor"]) == 0
    assert ("is-active", "--quiet", jobs.TIMER) in manager
    assert "enabled and active" in capsys.readouterr().out

    def inactive(*args):
        return subprocess.CompletedProcess(
            args, int(args[0] in ("is-failed", "is-active")), "", ""
        )

    monkeypatch.setattr(jobs, "_systemctl", inactive)
    assert cli.main(["doctor"]) == 1
    assert "is not active" in capsys.readouterr().out


def test_no_manager_reports_manual_fallback(home, monkeypatch, capsys):
    def offline(*args):
        raise OSError("no user bus")

    monkeypatch.setattr(jobs, "_local_session", lambda home: True)
    monkeypatch.setattr(jobs, "_systemctl", offline)
    answers = home / "answers.yaml"
    answers.write_text(
        "name: Tester\nprimary-goal: linux\nprojects-dir: projects\n"
        "platform: linux\nbootstrap-now: false\n"
    )
    assert cli.main(["init", "--answers", str(answers), "--target", "cursor"]) == 0
    assert "uv run agam watchdog" in capsys.readouterr().err
    assert cli.main(["doctor"]) == 0
    assert "no user bus" in capsys.readouterr().out
    assert cli.main(["uninstall", "--confirm"]) == 0
    assert not jobs.installed(home)


def test_staged_home_cannot_control_the_real_bus(home, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home.parent / "unrelated"))
    install(home)
    assert jobs.unit_dir(home) == home / ".config/systemd/user"
    with pytest.raises(OSError, match="staged home"):
        jobs.enable(home)
    assert cli.main(["uninstall", "--confirm"]) == 0
    assert not jobs.installed(home)


def test_partial_removal_leaves_timer_until_last_agent(home, manager, capsys):
    folder = jobs.unit_dir(home)
    folder.mkdir(parents=True)
    (folder / "agent-notify-fail@.service").touch()
    notifier = home / ".local/bin/agent-notify"
    notifier.parent.mkdir(parents=True)
    notifier.touch(mode=0o700)
    install(home, "codex", "cursor")
    hook = home / ".codex/hooks/agam/scope_guard.py"
    assert hook.exists()
    service_dropin = folder / f"{jobs.SERVICE}.d/90-notify.conf"
    assert "unit-ok" in service_dropin.read_text()
    custom = service_dropin.with_name("custom.conf")
    custom.write_text("keep")
    assert cli.main(["uninstall", "--target", "codex", "--confirm"]) == 0
    assert not hook.exists()
    assert "scope_guard" not in (home / ".codex/hooks.json").read_text()
    assert cli.main(["uninstall"]) == 0
    assert "user timer" in capsys.readouterr().out
    assert manager == []
    assert jobs.installed(home)
    assert cli.main(["uninstall", "--confirm"]) == 0
    assert ("disable", "--now", jobs.TIMER) in manager
    assert ("stop", jobs.SERVICE) in manager
    assert manager[-1] == ("daemon-reload",)
    assert not jobs.installed(home)
    assert not service_dropin.exists()
    assert custom.read_text() == "keep"
    assert list(home.glob(".agam.uninstalled-*/knowledge/graph.db"))


def test_failed_stop_preserves_agent_and_data(home, monkeypatch, manager):
    install(home)

    def fail_stop(*args):
        return subprocess.CompletedProcess(args, int(args[0] == "stop"), "", "busy")

    monkeypatch.setattr(jobs, "_systemctl", fail_stop)
    assert cli.main(["uninstall", "--confirm"]) == 1
    assert jobs.installed(home)
    assert (home / ".agam/knowledge/graph.db").exists()
    assert (home / ".codex/hooks/agam/graph_recall.py").exists()


@pytest.mark.skipif(not shutil.which("uv"), reason="installed hooks require uv")
def test_manual_watchdog_processes_real_graph_without_model(home, monkeypatch):
    install(home)
    root = home / ".agam"
    (root / "queue").mkdir()
    transcript = home / "synthetic.jsonl"
    transcript.write_text(
        '{"type":"user","content":"test"}\n' * 3
        + json.dumps(
            {"type": "assistant", "content": str(home / "coding/smoke/file.py")}
        )
    )
    entry = {
        "session_id": uuid.uuid4().hex,
        "agent": "claude",
        "transcript_path": str(transcript),
    }
    (root / "queue/test.json").write_text(json.dumps(entry))
    monkeypatch.setenv("AGAM_GRAPH_ONLY", "1")
    monkeypatch.setenv("AGAM_INVOKER", "host")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.setenv("TMPDIR", str(home))
    assert cli.main(["watchdog"]) == 0
    assert (root / "processed/test.json").exists()
    with sqlite3.connect(root / "knowledge/graph.db") as db:
        assert db.execute(
            "SELECT type FROM entities WHERE name='smoke'"
        ).fetchone() == ("project",)
    assert not (home / ".claude/knowledge/graph.db").exists()


def test_offline_uninstall_preserves_enabled_timer_and_queue(
    home, manager, monkeypatch
):
    install(home)
    units = jobs.unit_dir(home)
    wants = units / "timers.target.wants"
    wants.mkdir()
    (wants / jobs.TIMER).symlink_to(units / jobs.TIMER)

    def unavailable(*args):
        raise OSError("user bus offline")

    monkeypatch.setattr(jobs, "_systemctl", unavailable)
    assert cli.main(["uninstall", "--confirm"]) == 1
    assert jobs.installed(home)
    assert (home / ".agam/knowledge/graph.db").exists()
    assert (home / ".codex/hooks/agam/graph_recall.py").exists()


def test_status_reports_failed_service_even_with_active_timer(
    home, manager, monkeypatch, capsys
):
    install(home)
    monkeypatch.setattr(
        jobs, "_systemctl", lambda *args: subprocess.CompletedProcess(args, 0, "", "")
    )
    monkeypatch.setattr("agam.bootstrap._discover_container", lambda: None)
    assert cli.main(["status"]) == 0
    assert "service failed" in capsys.readouterr().out
    assert cli.main(["doctor"]) == 1
    assert "journalctl --user -u agam-watchdog.service" in capsys.readouterr().out


def test_manual_pin_overrides_saved_cli_without_reusing_its_binary(home, monkeypatch):
    install(home)
    monkeypatch.delenv("AGAM_LLM_CLI_PATH")
    monkeypatch.setenv("AGAM_LLM_CLI_PIN", "claude")

    def run(cmd, *, env, cwd):
        assert env["AGAM_LLM_CLI_PIN"] == "claude"
        assert env["AGAM_LLM_CLI_PATH"] == ""
        assert cwd == home
        return subprocess.CompletedProcess(cmd, 42)

    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main(["watchdog"]) == 42
