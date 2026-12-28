"""Run both standalone lesson hooks against a shared graph and session cache."""

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from agam import cli

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "src/agam/hooks"
PRE = HOOKS / "lesson_activate.py"
POST = HOOKS / "lesson_activate_post.py"


pytestmark = pytest.mark.usefixtures("guard_claude_files")


@pytest.fixture
def graph(tmp_path, monkeypatch):
    kg = tmp_path / "knowledge/graph.db"
    kg.parent.mkdir()
    with closing(sqlite3.connect(kg)) as db:
        db.executescript((ROOT / "knowledge/graph-schema.sql").read_text())
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path))
    return kg


def _lesson(graph, name="cert-fix", severity="high", **triggers):
    with closing(sqlite3.connect(graph)) as db, db:
        entity = db.execute(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?, 'lesson', ?, '0', '0')",
            (name, f"Advice for {name}"),
        )
        props = {"severity": severity}
        for key, value in triggers.items():
            if key == "reminder":
                props[key] = value
            else:
                props["trigger-" + key] = json.dumps(value)
        db.executemany(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,'0')",
            [(entity.lastrowid, k, v) for k, v in props.items()],
        )


def _run(graph, hook, tool="Bash", **fields):
    tmp = graph.parent.parent
    result = subprocess.run(
        ["uv", "run", "--script", str(hook)],
        env={**os.environ, "AGAM_KG_PATH": str(graph), "TMPDIR": str(tmp)},
        input=json.dumps({"session_id": "test", "tool_name": tool, **fields}),
        cwd=tmp, capture_output=True, text=True, timeout=30, check=True,
    )
    assert "Traceback" not in result.stderr
    if not result.stdout:
        return ""
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == ("PreToolUse" if hook == PRE else "PostToolUse")
    assert "LESSON ACTIVATION" in output["additionalContext"]
    return output["additionalContext"]


@pytest.mark.parametrize("hook", [PRE, POST])
@pytest.mark.parametrize("missing", [False, True])
def test_empty_or_missing_graph_is_silent(graph, hook, missing):
    if missing:
        graph.unlink()
    assert not _run(graph, hook, tool_input={"command": "pip install"}, tool_output="failed")


@pytest.mark.parametrize("hook", [PRE, POST])
def test_read_is_ignored_even_with_matches(graph, hook):
    _lesson(graph, tool=["pip"], file=["config"], error=["failed"])
    assert not _run(graph, hook, "Read", tool_input={"command": "pip", "file_path": "config"}, tool_output="failed")


@pytest.mark.parametrize("command", ["ls", "git status"])
def test_short_or_unmatched_command_is_silent(graph, command):
    _lesson(graph, tool=["ls", "pip install"])
    assert not _run(graph, PRE, tool_input={"command": command})


@pytest.mark.parametrize("with_file_lesson", [False, True])
def test_bash_matches_only_command_triggers(graph, with_file_lesson):
    _lesson(graph, tool=["pip install"])
    if with_file_lesson:
        _lesson(graph, "file-only", file=["pip"])
    text = _run(graph, PRE, tool_input={"command": "PIP install requests"})
    assert "cert-fix" in text and "file-only" not in text
    assert "matched in command" in text


@pytest.mark.parametrize("field", ["tool_output", "tool_response"])
def test_post_matches_error_patterns(graph, field):
    _lesson(graph, error=["certificate.*failed"])
    text = _run(graph, POST, **{field: {"stderr": "SSL: CERTIFICATE_VERIFY_FAILED"}})
    assert "cert-fix" in text and "Error pattern matched" in text


def test_post_ignores_empty_output(graph):
    _lesson(graph, error=["failed"])
    assert not _run(graph, POST, tool_output={"stdout": "", "stderr": ""})


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit"])
def test_file_triggers_include_reminder(graph, tool):
    _lesson(graph, "mirror", file=["/configs/prod.yaml"], reminder="Update staging")
    text = _run(graph, PRE, tool, tool_input={"file_path": "/repo/configs/PROD.yaml"})
    assert "Advice for mirror" in text and "ACTION: Update staging" in text
    assert "matched in file path" in text


@pytest.mark.parametrize("triggers", [{"file": ["prod.yaml"]}, {"tool": ["README"]}])
def test_edit_without_matching_file_trigger_is_silent(graph, triggers):
    _lesson(graph, **triggers)
    assert not _run(graph, PRE, "Edit", tool_input={"file_path": "/repo/README.md"})


def test_edit_deduplicates_across_paths_in_a_session(graph):
    _lesson(graph, file=["/once/"])
    assert "cert-fix" in _run(graph, PRE, "Edit", tool_input={"file_path": "/once/foo"})
    assert not _run(graph, PRE, "Edit", tool_input={"file_path": "/once/bar"})


def test_patch_and_failed_command_share_seen_lessons(graph):
    for name, severity in (("deferred", "low"), ("first", "high"), ("second", "medium")):
        _lesson(graph, name, severity, file=["one.py", "two.py"], error=["[invalid"])
    patch = "*** Begin Patch\n*** Add File: two.py\n*** Update File: one.py\n*** End Patch"
    text = _run(graph, PRE, "apply_patch", tool_input={"command": patch})
    assert text.index("first") < text.index("second")
    assert text.count("'two.py'") == 2 and "deferred" not in text
    # An invalid regex still matches literally. Only emitted lessons count as seen.
    text = _run(graph, POST, tool_response="[invalid input", tool_output="ignored")
    assert "deferred" in text and "first" not in text and "second" not in text
    assert not _run(graph, POST, tool_output="[invalid input")


@pytest.mark.parametrize("hook", [PRE, POST])
def test_retired_lessons_stop_triggering_with_a_warm_cache(graph, hook):
    _lesson(graph, "old", tool=["deploy"], error=["missing field"])
    assert not _run(graph, PRE, tool_input={"command": "unmatched"})
    cache = graph.parent.parent / "lesson-triggers-test.json"
    assert json.loads(cache.read_text())["error"][0]["lesson"] == "old"
    assert cli.main(["obsolete", "old"]) == 0
    assert not _run(graph, hook, tool_input={"command": "deploy"}, tool_output="missing field")
    assert not json.loads(cache.read_text())["error"]
