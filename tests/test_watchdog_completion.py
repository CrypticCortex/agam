import io
import json
import subprocess

import pytest

from tests.test_watchdog_inner import _load_inner


@pytest.mark.parametrize("sync_rc,apply_rc,expected", [(1, 0, 1), (0, 1, 1), (0, 0, 0)])
def test_inventory_success_cannot_hide_failed_enrichment(tmp_path, monkeypatch, sync_rc, apply_rc, expected):
    for variable in ("AGAM_HOME", "AGAM_DATA_HOME", "AGAM_PROMPTS_DIR", "AGAM_HOOKS_DIR", "AGAM_TOOLS_DIR"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setenv("AGAM_WORK_LOG", str(tmp_path / "work-log.md"))
    inner = _load_inner()
    monkeypatch.setattr(inner, "GRAPH_ONLY", False)
    monkeypatch.setattr(inner, "LLM_CLI", "codex")
    (tmp_path / "graph_update.py").write_text("synthetic")
    transcript = tmp_path / "chat.jsonl"
    transcript.write_text('{}\n')
    monkeypatch.setattr(inner, "fill", lambda *args, **kwargs: "synthetic prompt")
    monkeypatch.setattr(inner, "_slice_transcript_for_sonnet", lambda path, since, sid: (path, 0, 0))
    def model(prompt, *, model, **kwargs):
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
