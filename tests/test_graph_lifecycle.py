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


def test_kg_path_uses_installed_python_and_bidirectional_edges(graph, capfd):
    for name in ("alpha", "beta", "gamma", "delta", "island"):
        assert cli.main(["kg", "entity", name, "tool", "example"]) == 0
    with sqlite3.connect(graph) as db:
        db.executemany("INSERT INTO relationships(source_id,target_id,relation,created) VALUES(?,?,?,'0')",
                       [(1, 2, "uses"), (3, 2, "includes"), (2, 4, "mentions"), (4, 3, "depends")])
    assert cli.main(["kg", "path", "alpha", "gamma"]) == 0
    output = capfd.readouterr().out
    assert "2 hops" in output and "beta --[~includes]--> gamma" in output
    assert cli.main(["kg", "path", "alpha", "island"]) == 0
    assert "No path" in capfd.readouterr().out
    assert cli.main(["kg", "path", "ALPHA", "alpha"]) == 0
    assert "0 hops" in capfd.readouterr().out


def test_invalid_and_scoped_supersession_make_no_changes(graph, monkeypatch):
    for name in ("first", "second"):
        assert cli.main(["kg", "entity", name, "decision", "demo"]) == 0
    for blank in ("", " ", "---"):
        assert cli.main(["supersede", "--", "first", blank]) == 1
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    for args in (["supersede", "first", "second"], ["obsolete", "first"], ["repair"], ["digest"]):
        assert cli.main(args) == 1
    with sqlite3.connect(graph) as db:
        assert db.execute("SELECT COUNT(*) FROM properties").fetchone()[0] == 0


def test_boot_and_cursor_digest_drop_superseded_lessons(graph, monkeypatch, tmp_path, capsys):
    from agam.tools import agam_context

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agam_context, "AGAM_KG_PATH", graph)
    monkeypatch.setattr(agam_context, "AGAM_HOME", tmp_path)
    monkeypatch.setattr(agam_context, "_watchdog_sync_status", lambda: "")
    monkeypatch.setattr(agam_context, "_load_identity_digest", lambda: ("", ""))
    (tmp_path / "pyproject.toml").touch()
    with sqlite3.connect(graph) as db:
        db.execute("INSERT INTO entities(name,type,description,created,updated) VALUES('old','lesson','gone-example','0','0')")
        db.execute("INSERT INTO entities(name,type,description,created,updated) VALUES('new','lesson','new-example','0','0')")
        db.execute("""INSERT INTO properties(entity_id,key,value,updated)
                      VALUES(1,'trigger-context','["python-project"]','0'), (1,'severity','high','0')""")
    agam_context.cmd_boot()
    assert "gone-example" in capsys.readouterr().out
    assert cli.main(["supersede", "old", "new"]) == 0
    agam_context.cmd_boot()
    agam_context.cmd_render_rule()
    output = capsys.readouterr().out
    assert "gone-example" not in output and "new-example" in output


@pytest.mark.parametrize("same_scope", [True, False])
def test_materialized_successor_names_stay_within_vault(graph, same_scope):
    from agam.knowledge_materializer import _copy_scope

    with sqlite3.connect(graph) as source, sqlite3.connect(":memory:") as target:
        target.executescript((Path(__file__).parents[1] / "knowledge/graph-schema.sql").read_text())
        source.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,'decision','[PORTABLE] demo','0','0')",
            [("first",), ("confidential-choice",)],
        )
        source.execute("INSERT INTO properties(entity_id,key,value,updated) VALUES(1,'superseded-by','confidential-choice','0')")
        routes = {1: "portable-guidance", 2: "portable-guidance" if same_scope else "restricted"}
        counts = _copy_scope(source, target, routes, "portable-guidance")
        names = list(target.execute("SELECT value FROM properties WHERE key='superseded-by'"))
        assert names == ([("confidential-choice",)] if same_scope else [])
        assert counts[2] == len(names)


def test_import_is_atomic_and_refreshes_both_indexes(graph, tmp_path, capfd):
    import json

    path = tmp_path / "data.json"
    payload = {
        "entities": [
            {"name": "BlueTool", "type": "tool", "description": "previousword"},
            {"name": "index", "type": "service"},
        ],
        "relationships": [{"source": "BlueTool", "target": "index", "relation": "uses", "weight": 0.4}],
        "properties": [{"entity": "BlueTool", "key": "owner", "value": "team"}],
    }
    path.write_text(json.dumps(payload))
    assert cli.main(["kg", "import", str(path)]) == 0
    payload["entities"][0]["description"] = "updatedword"
    path.write_text(json.dumps(payload))
    assert cli.main(["kg", "import", str(path)]) == 0
    with sqlite3.connect(graph) as db:
        assert db.execute("SELECT weight FROM relationships").fetchall() == [(0.4,)]
        assert db.execute("SELECT value FROM properties").fetchall() == [("team",)]
        for table in ("entities_fts", "entities_fts_v2"):
            assert db.execute(f"SELECT name FROM {table} WHERE {table} MATCH 'updatedword'").fetchall() == [("blue-tool",)]
            assert not db.execute(f"SELECT name FROM {table} WHERE {table} MATCH 'previousword'").fetchall()
    payload["entities"].append({"name": "partial", "type": "tool"})
    payload["properties"].append({"entity": "partial", "key": "bad"})
    path.write_text(json.dumps(payload))
    assert cli.main(["kg", "import", str(path)]) != 0
    with sqlite3.connect(graph) as db:
        assert db.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 2
    assert "partial" not in graph.with_name("entity-names.txt").read_text()
