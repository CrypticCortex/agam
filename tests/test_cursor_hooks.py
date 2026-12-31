"""End-to-end tests for the Cursor hook scripts (run as subprocesses)."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agam.agents import CursorAgent

REPO = Path(__file__).parent.parent
HOOKS = REPO / "src" / "agam" / "hooks"
FIXTURES = Path(__file__).parent / "fixtures" / "cursor"


def _run(hook, stdin_obj, data_home):
    env = {"PATH": os.defpath, "AGAM_DATA_HOME": str(data_home)}
    return subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(stdin_obj),
        capture_output=True, text=True, env=env, timeout=30,
    )


@pytest.fixture(params=["source", "installed"])
def hooks(tmp_path, request):
    if request.param == "source":
        return HOOKS
    CursorAgent().install(tmp_path)
    return tmp_path / ".cursor" / "hooks"


@pytest.mark.parametrize("extra,expected", [
    ({}, "sess-1"), ({"conversation_id": "conversation-2"}, "conversation-2"),
])
def test_session_end_enqueues_real_work(tmp_path, hooks, extra, expected):
    data_home = tmp_path / ".agam"
    r = _run(
        hooks / "cursor_session_end.py",
        {
            "session_id": "sess-1",
            **extra,
            "transcript_path": str(FIXTURES / "transcript_with_tools.jsonl"),
            "workspace_roots": [str(tmp_path / "myproj")],
        },
        data_home,
    )
    assert r.returncode == 0, r.stderr
    (queue_file,) = (data_home / "queue").glob("*.json")
    entry = json.loads(queue_file.read_text())
    assert entry["session_id"] == expected
    assert entry["context"] == "cursor"
    assert entry["agent"] == "cursor"
    assert entry["cwd"] == str(tmp_path / "myproj")
    assert entry["transcript_path"].endswith("transcript_with_tools.jsonl")


@pytest.mark.parametrize(
    "turns, edit, signal, queued",
    [
        (6, {"name": "StrReplace"}, "FIXED", True),
        (6, {"file_path": "a.py"}, "x" * 20_000 + " merged", True),
        (5, {"name": "Write"}, "shipped", False),
        (6, {"name": "Read"}, "shipped", False),
        (6, {"name": "Edit"}, "working", False),
        (6, {"name": "Edit"}, "fixed " + "x" * 20_000, False),
    ],
    ids=["edit", "file-path", "too-short", "no-edit", "no-signal", "stale-signal"],
)
def test_session_end_gate_ignores_malformed_turns(tmp_path, turns, edit, signal, queued):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        '{"role":"user"\nnull\n\n'
        + '{"role":"user"}\n' * turns
        + json.dumps({"role": "assistant", "tool": edit, "text": signal})
    )
    r = _run(HOOKS / "cursor_session_end.py", {"transcript_path": str(transcript)}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert any((tmp_path / "queue").glob("*.json")) == queued


@pytest.mark.parametrize("filename", ["transcript_text_only.jsonl", "nope.jsonl"])
def test_session_end_skips_trivial_or_missing_transcript(tmp_path, filename):
    r = _run(
        HOOKS / "cursor_session_end.py",
        {"session_id": "s", "transcript_path": str(FIXTURES / filename)},
        tmp_path,
    )
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "queue").exists()


def _seed_kg(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE entities (id INTEGER PRIMARY KEY, name TEXT, type TEXT, "
        "description TEXT, created TEXT, updated TEXT, last_referenced TEXT);"
        "CREATE TABLE properties (entity_id INTEGER, key TEXT, value TEXT, updated TEXT);"
    )
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('agam', 'project', 'memory layer', '2026-01-01', '2026-06-18')"
    )
    conn.commit()
    conn.close()


def test_stop_writes_rule(tmp_path, hooks):
    data_home = tmp_path / ".agam"
    (data_home / "knowledge").mkdir(parents=True)
    (data_home / "config.yaml").write_text("name: Kalyan\nprimary-goal: ship\n")
    _seed_kg(data_home / "knowledge" / "graph.db")

    workspace = tmp_path / "myproj"
    (workspace / ".git" / "info").mkdir(parents=True)

    r = _run(
        hooks / "cursor_stop.py",
        {"status": "completed", "loop_count": 0, "workspace_roots": [str(workspace)]},
        data_home,
    )
    assert r.returncode == 0, r.stderr
    rule = workspace / ".cursor" / "rules" / "agam.mdc"
    assert rule.exists()
    text = rule.read_text()
    assert "alwaysApply: true" in text
    assert "agam" in text
    # git-excluded
    assert "/.cursor/rules/agam.mdc" in (workspace / ".git" / "info" / "exclude").read_text()


def test_stop_noop_without_workspace(tmp_path):
    r = _run(
        HOOKS / "cursor_stop.py",
        {"status": "completed", "loop_count": 0, "workspace_roots": []},
        tmp_path,
    )
    assert r.returncode == 0
    assert r.stdout.strip() == "{}"
