"""Recall receipts, driven through the shipped recall and Stop hooks."""

import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys

import pytest

from agam import cli
from agam.tools import graph_receipts
from tests.test_graph_recall import _run_hook, scoped_graph_env  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _add(path, *entities):
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,'tool',?,'t','t')",
            entities)


def _rows(directory):
    with sqlite3.connect(directory / graph_receipts.FILENAME) as db:
        return db.execute("SELECT agent,session,entity,used_at FROM receipts ORDER BY entity").fetchall()


@pytest.fixture
def claude(tmp_path):
    kg = tmp_path / "knowledge" / "graph.db"
    kg.parent.mkdir()
    with sqlite3.connect(kg) as db:
        db.executescript((ROOT / "knowledge/graph-schema.sql").read_text())
    _add(kg, ("alpha-tool", "First."), ("beta-tool", "Second."))
    (kg.parent / "entity-names.txt").write_text("alpha-tool\nbeta-tool\n")
    (tmp_path / "tmp").mkdir()
    env = {**os.environ, "AGAM_KG_PATH": str(kg), "AGAM_RECALL_AGENT": "claude",
           "AGAM_CONTEXT_TOOL": str(tmp_path / "none"), "AGAM_VAULT_DIR": str(tmp_path / "none"),
           "TMPDIR": str(tmp_path / "tmp")}

    def run(hook, **payload):
        result = subprocess.run(
            [sys.executable, str(ROOT / "src/agam/hooks" / hook)], env=env, text=True,
            input=json.dumps({"session_id": "s1", **payload}), capture_output=True, timeout=30)
        assert (result.returncode, result.stderr) == (0, "")
        return result.stdout

    return kg.parent, run


def test_claude_receipts_hold_a_hashed_session_beside_the_graph(claude):
    directory, run = claude
    output = run("graph_recall.py", prompt="use alpha-tool")
    assert "alpha-tool" in output
    ((agent, session, entity, used),) = _rows(directory)
    assert (agent, entity, used) == ("claude", "alpha-tool", None)
    assert len(session) == 64 and b"s1" != session.encode()
    assert stat.S_IMODE((directory / graph_receipts.FILENAME).stat().st_mode) == 0o600
    with sqlite3.connect(directory / "graph.db") as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='receipts'").fetchone()


def test_a_broken_receipt_file_does_not_change_recall(claude, tmp_path):
    directory, run = claude
    good = run("graph_recall.py", prompt="use alpha-tool")
    (directory / graph_receipts.FILENAME).write_bytes(b"broken" * 200)
    for state in (tmp_path / "tmp").glob("agam-codex-state-*/*"):
        state.unlink()
    assert run("graph_recall.py", prompt="use alpha-tool") == good
    run("graph_update.py", last_assistant_message="alpha-tool")


def test_a_locked_receipt_file_does_not_hold_up_recall(claude):
    directory, run = claude
    run("graph_recall.py", prompt="use alpha-tool")
    with sqlite3.connect(directory / graph_receipts.FILENAME) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        assert "beta-tool" in run("graph_recall.py", prompt="use beta-tool")
    assert [row[2] for row in _rows(directory)] == ["alpha-tool"]


def test_symlinked_receipt_file_is_not_followed(claude, tmp_path):
    directory, run = claude
    target = tmp_path / "elsewhere"
    (directory / graph_receipts.FILENAME).symlink_to(target)
    assert "alpha-tool" in run("graph_recall.py", prompt="use alpha-tool")
    assert not target.exists()


def test_stop_marks_exact_names_on_every_turn(claude, tmp_path):
    directory, run = claude
    run("graph_recall.py", prompt="use alpha-tool and beta-tool")
    # A name inside a longer name is another entity.
    run("graph_update.py", last_assistant_message="my-alpha-tool, beta-tools and Beta-Tool")
    assert [row[3] for row in _rows(directory)] == [None, None]
    # The hook already ran for this session, so its flag makes the rest exit early.
    (tmp_path / "tmp" / "graph-update-s1").write_text("done")
    run("graph_update.py", last_assistant_message="I used `beta-tool`.")
    assert [bool(row[3]) for row in _rows(directory)] == [False, True]


def test_codex_counts_only_lines_inside_the_budget(kg_env, tmp_path, monkeypatch, capsys):
    env, kg, _ = kg_env
    scopes = pathlib.Path(env["AGAM_KNOWLEDGE_SCOPE_ROOT"])
    names = [f"wide-{word}" for word in ("one", "two", "three", "four")]
    for scope, prefix in ((env["AGAM_TEST_GUIDANCE_ID"], "a"), (env["AGAM_TEST_SOLUTIONS_ID"], "b")):
        (store,) = (scopes / scope).glob("*/graph.db")
        _add(store, *((f"{prefix}-{n}", f"[VAULT:{scope}] " + "x" * 600) for n in names))
    prompt = "compare " + " ".join(f"{p}-{n}" for p in "ab" for n in names)
    result = _run_hook(env, {"session_id": "s1", "prompt": prompt}, cwd=str(tmp_path))
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    survived = {line.split()[0] for line in context.splitlines() if " [tool]: " in line}
    assert 0 < len(survived) < 8 and "omitted" in context
    assert {row[2] for row in _rows(scopes.parent)} == survived
    assert not list(scopes.rglob(graph_receipts.FILENAME))

    monkeypatch.setenv("AGAM_KG_PATH", str(scopes.parent / "graph.db"))
    assert cli.main(["kg", "receipts"]) == 0
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()[:4]}
    assert lines["claude"].split() == ["claude", "0", "0", "0"]
    assert lines["codex"].split()[1:3] == ["1", str(len(survived))]
    assert lines["codex"].endswith("not measured") and lines["cursor"].endswith("not measured")


def test_receipts_report_works_before_any_recall(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGAM_KG_PATH", str(tmp_path / "graph.db"))
    assert cli.main(["kg", "receipts"]) == 0
    assert "claude" in capsys.readouterr().out and not list(tmp_path.iterdir())
