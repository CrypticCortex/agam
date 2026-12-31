import io
import json
import os
import sqlite3
import pathlib
import re
import subprocess

import pytest

from tests.test_watchdog_inner import _load_inner


def test_container_translates_queued_transcripts_only_for_agent_mounts(monkeypatch):
    inner = _load_inner()
    path = "/Users/A Name/.claude/projects/app/chat.jsonl"
    assert inner._transcript_path(path) == path
    monkeypatch.setenv("AGAM_CONTAINER_HOST_HOME", "/Users/A Name")
    assert inner._transcript_path(path) == "/home/node/.claude/projects/app/chat.jsonl"
    other = "/Users/A Name/.claude-archive/chat.jsonl"
    assert inner._transcript_path(other) == other


def _watchdog(tmp_path, monkeypatch):
    for variable in ("AGAM_HOME", "AGAM_DATA_HOME", "AGAM_HOOKS_DIR", "AGAM_TOOLS_DIR"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setenv("AGAM_WORK_LOG", str(tmp_path / "work-log.md"))
    monkeypatch.setenv("AGAM_PROMPTS_DIR", str(pathlib.Path(__file__).resolve().parents[1] / "prompts"))
    inner = _load_inner()
    monkeypatch.setattr(inner, "GRAPH_ONLY", False)
    (tmp_path / "graph_update.py").write_text("synthetic")
    transcript = tmp_path / "chat.jsonl"
    transcript.write_text('{}\n')
    monkeypatch.setattr(inner, "_slice_transcript_for_sonnet", lambda path, since, sid: (path, 0, 0))
    return inner


@pytest.mark.parametrize("sync_rc,apply_rc,expected", [(1, 0, 1), (0, 1, 1), (0, 0, 0)])
def test_inventory_success_cannot_hide_failed_enrichment(tmp_path, monkeypatch, sync_rc, apply_rc, expected):
    inner = _watchdog(tmp_path, monkeypatch)
    monkeypatch.setattr(inner, "LLM_CLI", "codex")
    transcript = tmp_path / "chat.jsonl"
    def model(prompt, *, model, **kwargs):
        assert "{{" not in prompt
        assert str(inner.WORK_LOG_PATH) in prompt
        assert ("Do not write files" in prompt) == (inner.LLM_CLI == "codex")
        if "haiku" not in model:
            assert f"in {inner.AGAM_HOME}." in prompt
        if "haiku" in model:
            return subprocess.CompletedProcess([], 0, stdout=json.dumps({"body": "SKIP"}), stderr="")
        proposals = {key: [] for key in inner.PROPOSALS_OUTPUT_SCHEMA["required"]}
        return subprocess.CompletedProcess([], sync_rc, stdout=json.dumps(proposals), stderr="")
    monkeypatch.setattr(inner, "run_claude", model)
    def process(args, **kwargs):
        rc = apply_rc if "apply_proposals.py" in str(args[0]) else 0
        return subprocess.CompletedProcess(args, rc, stdout="", stderr="")
    monkeypatch.setattr(inner.subprocess, "run", process)
    monkeypatch.setattr(inner.sys, "stdin", io.StringIO(json.dumps({"session_id": "s", "transcript_path": str(transcript), "cwd": str(tmp_path), "agent": "codex"})))
    assert inner.main() == expected
    log = (tmp_path / ".watchdog-log").read_text()
    assert '"partial"' in log if expected else '"done"' in log


def _claude_watchdog(tmp_path, monkeypatch, *, work_log_rcs, write_proposals=True, sync_rc=0, apply_rc=0):
    """Host `claude` flow with stubbed model + applier; returns (run_once, calls)."""
    inner = _watchdog(tmp_path, monkeypatch)
    monkeypatch.setattr(inner, "LLM_CLI", "claude")
    transcript = tmp_path / "chat.jsonl"
    calls = {"work_log": 0, "sync": 0, "apply": 0}
    work_log_rcs = list(work_log_rcs)

    def model(prompt, *, model, **kwargs):
        assert "{{" not in prompt
        assert str(inner.WORK_LOG_PATH) in prompt
        assert ("Do not write files" in prompt) == (inner.LLM_CLI == "codex")
        if "haiku" not in model:
            assert f"in {inner.AGAM_HOME}." in prompt
        if "haiku" in model:
            # Simulate a clean model exit with no journal entry.
            calls["work_log"] += 1
            return subprocess.CompletedProcess([], work_log_rcs.pop(0), stdout="", stderr="")
        calls["sync"] += 1
        if write_proposals:
            path = re.search(r"(/\S+proposals\S*\.json)", prompt).group(1).rstrip("`'\".,)")
            pathlib.Path(path).write_text(json.dumps({"lesson": [{"title": "L", "body": "b"}]}))
        return subprocess.CompletedProcess([], sync_rc, stdout="", stderr="")

    monkeypatch.setattr(inner, "run_claude", model)

    def process(args, **kwargs):
        if "apply_proposals.py" in str(args[0]):
            calls["apply"] += 1
            return subprocess.CompletedProcess(args, apply_rc, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(inner.subprocess, "run", process)
    entry = json.dumps({"session_id": "s", "transcript_path": str(transcript), "cwd": str(tmp_path), "agent": "claude"})

    def run_once():
        monkeypatch.setattr(inner.sys, "stdin", io.StringIO(entry))
        return inner.main()

    return run_once, calls


def test_clean_exit_without_work_log_output_is_a_skip_not_a_failure(tmp_path, monkeypatch):
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[0])
    assert run_once() == 0
    assert calls == {"work_log": 1, "sync": 1, "apply": 1}
    log = (tmp_path / ".watchdog-log").read_text()
    assert '"work-log-skip"' in log and '"done"' in log


def test_clean_sync_without_proposals_is_nothing_to_apply(tmp_path, monkeypatch):
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[0], write_proposals=False)
    assert run_once() == 0
    assert calls == {"work_log": 1, "sync": 1, "apply": 0}
    assert '"done"' in (tmp_path / ".watchdog-log").read_text()


def _last_row(tmp_path):
    return json.loads((tmp_path / ".watchdog-log").read_text().strip().splitlines()[-1])


def test_failed_work_log_still_applies_proposals_once_and_finishes(tmp_path, monkeypatch):
    # Applying is not idempotent: once proposals are applied, a retry would
    # duplicate them, so the attempt is "done" even though the work log failed.
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[1])
    assert run_once() == 0
    assert calls == {"work_log": 1, "sync": 1, "apply": 1}
    row = _last_row(tmp_path)
    assert row["event"] == "done" and row["work_log_ok"] is False and row["apply_ok"] is True


def test_failed_work_log_with_nothing_to_apply_is_retried(tmp_path, monkeypatch):
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[1], write_proposals=False)
    assert run_once() == 1
    assert calls == {"work_log": 1, "sync": 1, "apply": 0}
    assert _last_row(tmp_path)["event"] == "partial"


def test_failed_sync_is_retried_without_applying(tmp_path, monkeypatch):
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[0], sync_rc=1)
    assert run_once() == 1
    assert calls == {"work_log": 1, "sync": 1, "apply": 0}
    assert _last_row(tmp_path)["event"] == "partial"


def test_failed_apply_is_retried(tmp_path, monkeypatch):
    run_once, calls = _claude_watchdog(tmp_path, monkeypatch, work_log_rcs=[0], apply_rc=1)
    assert run_once() == 1
    assert calls == {"work_log": 1, "sync": 1, "apply": 1}
    row = _last_row(tmp_path)
    assert row["event"] == "partial" and row["apply_ok"] is False


def test_dead_lettered_entry_still_holds_the_session(tmp_path):
    from tests import test_watchdog_shell as shell

    home = shell._make_home(tmp_path)
    # "entry=flap" is the marker the fake docker shim greps to pick the exit code.
    entry = json.dumps({"session_id": "entry=flap", "transcript_path": "/t/chat.jsonl", "cwd": "/w", "agent": "claude"})
    (home / "queue" / "flap.json").write_text(entry)
    bin_dir = tmp_path / "bin"
    shell._write_fake_docker(bin_dir, ps_stdout="my-claude-x ghcr.io/anthropic/claude-code:latest",
                             exec_rc_map={"flap": 1})
    env = shell._env(home, bin_dir, AGAM_MAX_RETRIES="2")
    for _ in range(2):
        assert shell._run(env).returncode == 0
    deadletters = list((home / "queue-errors").glob("flap*.json"))
    assert len(deadletters) == 1
    assert json.loads(deadletters[0].read_text()) == json.loads(entry)


def test_graph_only_drains_existing_codex_snapshot(tmp_path):
    from agam.installer import run_install

    run_install(
        {"name": "Test", "platform": "other", "bootstrap-now": False,
         "primary-goal": "test", "projects-dir": str(tmp_path / "coding")},
        targets=["codex"], home=tmp_path, write_plist=False,
    )
    data = tmp_path / ".agam"
    snapshot = data / "transcripts/codex/legacy-1.jsonl"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(
        '{"type":"user","content":"request"}\n' * 6
        + '{"type":"assistant","content":"Built /workspaces/coding/legacy/main.py"}\n'
    )
    graph = data / "knowledge/graph.db"
    subprocess.run(
        [str(data / "hooks/agam_watchdog_inner.py")],
        input=json.dumps({"agent": "codex", "session_id": "legacy", "transcript_path": str(snapshot)}),
        env={**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
             "AGAM_GRAPH_ONLY": "1", "AGAM_KG_PATH": str(graph)},
        cwd=tmp_path, text=True, check=True, timeout=30,
    )
    with sqlite3.connect(graph) as db:
        assert db.execute("""
            SELECT p.value FROM entities e JOIN properties p ON p.entity_id=e.id
            WHERE e.name='legacy' AND p.key='source-agent'
        """).fetchone() == ("codex",)
