"""The consolidation report lists candidates and changes nothing."""

import pathlib
import sqlite3
from datetime import date

import pytest

from agam import cli
from agam.tools import graph_receipts, graph_sources
from agam.tools.graph_consolidation import report

ROOT = pathlib.Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 29)


@pytest.fixture
def kg(tmp_path, monkeypatch):
    path = tmp_path / "graph.db"
    with sqlite3.connect(path) as db:
        db.executescript((ROOT / "knowledge/graph-schema.sql").read_text())
    monkeypatch.setenv("AGAM_KG_PATH", str(path))
    return path


def _add(kg, name, kind="tool", description="", updated="2026-12-28"):
    with sqlite3.connect(kg) as db:
        return db.execute(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,?,?,?)",
            (name, kind, description, updated, updated)).lastrowid


def _duplicates(kg):
    return [(rule, [fact["name"] for fact in facts])
            for rule, facts in report(kg, days=180, today=TODAY)["duplicates"]]


@pytest.mark.parametrize("names,rule", [
    (("graph-recall", "graphrecall"), "same letters"),
    (("graph-recall", "recall-graph"), "same words"),
])
def test_similar_names_are_likely_duplicates(kg, names, rule):
    for name in (*names, "graph-recall-hook"):
        _add(kg, name)
    assert _duplicates(kg) == [(rule, list(names))]


def test_equal_descriptions_need_the_same_type_and_some_text(kg):
    for name, kind, text in (("a", "tool", "Same  text"), ("b", "tool", "same text"),
                             ("c", "project", "same text"), ("d", "tool", ""), ("e", "tool", "")):
        _add(kg, name, kind, text)
    assert _duplicates(kg) == [("same type and description", ["a", "b"])]


def test_closed_facts_are_not_listed(kg):
    entity_id = _add(kg, "graphrecall", updated="2020-01-01")
    _add(kg, "graph-recall")
    with sqlite3.connect(kg) as db:
        db.execute("INSERT INTO properties(entity_id,key,value,updated) VALUES(?,'status','obsolete','t')",
                   (entity_id,))
    assert report(kg, days=180, today=TODAY) == {"duplicates": [], "unrestated": []}


def test_age_never_lists_lessons_or_decisions(kg):
    kinds = ("lesson", "decision", "insight", "correction", "Decision", "tool")
    for number, kind in enumerate(kinds):
        _add(kg, f"old-{number}", kind, updated="2020-01-01T00:00:00+00:00")
    _add(kg, "odd-date", updated="now")
    _add(kg, "edge", updated="2026-07-02")  # Exactly 180 days before TODAY.
    names = [fact["name"] for fact in report(kg, days=180, today=TODAY)["unrestated"]]
    assert names == ["old-5"]


def test_the_command_shows_sources_and_counts_and_changes_nothing(kg, capsys):
    entity_id = _add(kg, "stale-tool", updated="2020-01-01")
    _add(kg, "untracked-tool", updated="2020-01-02")
    with sqlite3.connect(kg) as db:
        for session in ("s1", "s2", "gone"):
            graph_sources.record_source(db, entity_id, ("claude", session), existed=False)
    graph_sources.withdraw(kg, "claude", "gone")
    graph_receipts.record_shown(
        kg.with_name(graph_receipts.FILENAME), "claude", "s9", ["stale-tool"])
    with sqlite3.connect(kg) as db:
        before = list(db.iterdump())
    assert cli.main(["kg", "consolidate", "--limit", "1"]) == 0
    output = capsys.readouterr().out
    assert "stale-tool [tool] last stated 2020-01-01; from 2 session(s)" in output
    assert "claude:s1" in output and "1 withdrawn; recalled in 1 session(s)" in output
    assert "claude:gone" not in output
    assert "untracked-tool" not in output and "Not stated again for 180 days: 2" in output
    assert cli.main(["kg", "consolidate"]) == 0
    assert "untracked-tool [tool] last stated 2020-01-02; from a source with no session" in capsys.readouterr().out
    with sqlite3.connect(kg) as db:
        assert list(db.iterdump()) == before


def test_old_graph_and_bad_arguments(kg, capsys):
    _add(kg, "only")
    assert cli.main(["kg", "consolidate"]) == 0
    with sqlite3.connect(kg) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='fact_sources'").fetchone()
    assert cli.main(["kg", "consolidate", "--days", "0"]) == 2
    kg.unlink()
    assert cli.main(["kg", "consolidate"]) == 1


def test_help_lists_the_report_commands(capsys):
    assert cli.main(["kg", "--help"]) == 0
    output = capsys.readouterr().out
    assert all(f"kg {name}" in output for name in ("retract", "receipts", "consolidate"))
