"""Exercise graph maintenance and recall together against the shipping schema."""

import sqlite3
from pathlib import Path

import pytest

from agam import cli
from agam.hooks import graph_recall, lesson_activate, lesson_activate_post


@pytest.fixture
def graph(tmp_path, monkeypatch):
    path = tmp_path / "knowledge/graph.db"
    path.parent.mkdir()
    with sqlite3.connect(path) as db:
        db.executescript((Path(__file__).parents[1] / "knowledge/graph-schema.sql").read_text())
    monkeypatch.delenv("AGAM_KG_PATH", raising=False)
    monkeypatch.delenv("AGAM_RECALL_AGENT", raising=False)
    monkeypatch.delenv("AGAM_INCLUDE_OBSOLETE", raising=False)
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(graph_recall, "DB_PATH", str(path))
    monkeypatch.setattr(graph_recall, "_LEGACY_ACTIVE", True)
    return path


def test_graph_command_and_supersession_are_atomic_and_idempotent(graph, monkeypatch):
    for entity in ("PriorChoice", "NewChoice", "NewerChoice"):
        assert cli.main(["kg", "entity", entity, "decision", "A test decision"]) == 0
    with sqlite3.connect(graph) as db:
        db.execute("INSERT INTO relationships(source_id,target_id,relation,created) VALUES(1,2,'uses','now')")
    for replacement in ("missing", "PriorChoice"):
        assert cli.main(["supersede", "PriorChoice", replacement]) == 1
    with sqlite3.connect(graph) as db:
        assert db.execute("SELECT COUNT(*) FROM properties").fetchone()[0] == 0
    for _ in range(2):
        assert cli.main(["supersede", "PriorChoice", "NewChoice", "--reason", "API_KEY=neverlogthis"]) == 0
    assert cli.main(["supersede", "NewChoice", "PriorChoice"]) == 1
    assert cli.main(["supersede", "PriorChoice", "NewerChoice"]) == 1
    with sqlite3.connect(graph) as db:
        old = dict(db.execute("SELECT key,value FROM properties WHERE entity_id=1"))
        new = dict(db.execute("SELECT key,value FROM properties WHERE entity_id=2"))
    assert old["superseded-by"] == "new-choice" and old["status"] == "obsolete"
    assert new["valid-from"] == old["superseded-at"]
    assert "neverlogthis" not in old["obsolete-reason"]
    names = ["PRIOR-CHOICE", "new-choice"]
    results, edges, _, connected = graph_recall.search_graph(names, [])
    assert [r["name"] for r in results] == ["new-choice"]
    assert not edges and not connected
    monkeypatch.setenv("AGAM_INCLUDE_OBSOLETE", "1")
    assert len(graph_recall.search_graph(names, [])[0]) == 2


def test_scoped_hook_cannot_open_operator_tool(graph, monkeypatch):
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    assert cli.main(["kg", "stats"]) == 1


@pytest.mark.parametrize("hook", [lesson_activate, lesson_activate_post])
def test_retired_lessons_stop_triggering_with_a_warm_cache(graph, monkeypatch, hook, tmp_path):
    monkeypatch.setattr(hook, "DB_PATH", str(graph))
    monkeypatch.setattr(hook, "CACHE_FILE", str(tmp_path / "cache.json"))
    with sqlite3.connect(graph) as db:
        db.execute("INSERT INTO entities(name,type,description,created,updated) VALUES('old','lesson','old','0','0')")
        db.execute("""INSERT INTO properties(entity_id,key,value,updated)
                      VALUES(1,'trigger-error','["missing field"]','0')""")
    assert hook.load_trigger_index()["error"]
    assert cli.main(["obsolete", "old"]) == 0
    assert not hook.load_trigger_index()["error"]


def test_lookup_work_is_bounded_by_local_matches(graph, monkeypatch):
    with sqlite3.connect(graph) as db:
        db.executemany("INSERT INTO entities(name,type,description,created,updated) VALUES(?,'tool','ok','0','0')",
                       ((f"tool-{i}",) for i in range(5000)))
        db.executemany("INSERT INTO properties(entity_id,key,value,updated) VALUES(?,'owner','me','0')",
                       ((i,) for i in range(1, 5001)))
        db.executemany("INSERT INTO relationships(source_id,target_id,relation,created) VALUES(?,?,'uses','0')",
                       ((i, i + 1) for i in range(1, 5000)))

    def connect():
        db = sqlite3.connect(graph)
        # An accidental full scan of entities/properties/edges would exceed this
        # virtual machine instruction budget, independent of wall clock speed.
        db.set_progress_handler(lambda: 1, 10000)
        return db

    monkeypatch.setattr(graph_recall, "_connect_db", connect)
    items, rels, props, connected = graph_recall.search_graph(["tool-4998"], [])
    assert items[0]["name"] == "tool-4998"
    assert len(rels) == len(connected) == 2
    assert props == ["tool-4998.owner = me"]
