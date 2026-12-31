"""Review a change against recorded graph evidence, with no graph writes."""

import json
import sqlite3
from pathlib import Path

import pytest

from agam import cli
from agam.tools import graph_sources


@pytest.fixture
def graph(tmp_path, monkeypatch):
    path = tmp_path / "graph.db"
    monkeypatch.setenv("AGAM_KG_PATH", str(path))
    monkeypatch.delenv("AGAM_RECALL_AGENT", raising=False)
    with sqlite3.connect(path) as db:
        db.executescript((Path(__file__).parents[1] / "knowledge/graph-schema.sql").read_text())
        db.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,?,'0','0')",
            [
                ("cache-policy", "decision", 'Use "local" storage.'),
                ("cache.py", "file", "Applies the policy."),
                ("cache-tests", "test", "Smoke checks."),
                ("cache-guide", "doc", "Configuration."),
                ("old-policy", "decision", "Closed."),
                ("dead-end", "service", "Behind an obsolete fact."),
                ("backend", "tool", "No longer supported."),
                ("User", "user", "Hub."),
                ("unrelated", "decision", "Unrelated to this task."),
            ],
        )
        db.executemany(
            "INSERT INTO relationships(source_id,target_id,relation,created) VALUES(?,?,?,'0')",
            [(2, 1, "implements"), (3, 2, "tests"), (1, 4, "documented-by"),
             (1, 5, "replaces"), (5, 6, "uses"), (1, 7, "uses"), (8, 1, "knows"),
             (8, 9, "knows"), (4, 3, "mentions")],
        )
        db.executemany(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,'0')",
            [(1, "rationale", "Bound memory."), (2, "path", "src/cache.py"),
             (3, "test", "tests/test_cache.py"), (4, "doc", "docs/cache.md"),
             (5, "status", "obsolete"), (1, "unrelated", "Do not dump properties.")],
        )
    return path


def _report(capsys, *options):
    assert cli.main(["kg", "dependencies", "CachePolicy", *options]) == 0
    return json.loads(capsys.readouterr().out)


def test_dependency_paths_include_change_evidence_and_honor_withdrawals(graph, capsys, monkeypatch):
    with sqlite3.connect(graph) as db:
        graph_sources.ensure_tables(db)
        db.executemany(
            "INSERT INTO relationship_sources VALUES(?,'claude',?,'0',?)",
            [(6, "only", "1"), (1, "withdrawn", "1"), (1, "live", None)],
        )
    before = graph.read_bytes()
    monkeypatch.setenv("AGAM_INCLUDE_OBSOLETE", "1")
    result = _report(capsys)
    assert result["status"] == "ok" and not result["truncated"]
    assert result["root"]["description"] == 'Use "local" storage.'
    assert result["root"]["properties"] == {"rationale": "Bound memory."}
    deps = {item["name"]: item for item in result["dependencies"]}
    assert set(deps) == {"cache.py", "cache-guide", "cache-tests"}
    assert deps["cache.py"]["properties"]["path"] == "src/cache.py"
    assert deps["cache-guide"]["properties"]["doc"] == "docs/cache.md"
    assert deps["cache-tests"]["depth"] == 2
    assert deps["cache-tests"]["properties"]["test"] == "tests/test_cache.py"
    path = deps["cache-tests"]["path"]
    assert [(p["source"], p["relation"], p["target"], p["direction"]) for p in path] == [
        ("cache.py", "implements", "cache-policy", "incoming"),
        ("cache-tests", "tests", "cache.py", "incoming"),
    ]
    assert graph.read_bytes() == before


def test_graph_dependencies_are_directed_and_bounded_on_legacy_graph(graph, capsys):
    outgoing = _report(capsys, "--direction", "outgoing", "--depth", "1")
    assert {d["name"] for d in outgoing["dependencies"]} == {"backend", "cache-guide"}
    incoming = _report(capsys, "--direction", "incoming")
    assert [d["name"] for d in incoming["dependencies"]] == ["cache.py", "cache-tests"]
    limited = _report(capsys, "--depth", "3", "--limit", "1")
    assert len(limited["dependencies"]) == 1 and limited["truncated"]
    cyclic = _report(capsys, "--depth", "3")
    assert len(cyclic["dependencies"]) == 4
    for option, value in [("--depth", "4"), ("--depth", "0"), ("--limit", "51")]:
        assert cli.main(["kg", "dependencies", "cache-policy", option, value]) == 2


def test_dependencies_never_open_the_private_graph_in_scoped_recall(graph, monkeypatch, capsys):
    for agent in ("codex", "cursor", "unknown"):
        monkeypatch.setenv("AGAM_RECALL_AGENT", agent)
        assert cli.main(["kg", "dependencies", "cache-policy"]) == 1
        output = capsys.readouterr()
        assert not output.out and "scoped recall" in output.err


def test_dependencies_do_not_create_a_missing_graph_or_reveal_an_obsolete_root(graph, capsys):
    assert cli.main(["kg", "dependencies", "old-policy"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "not_found"
    graph.unlink()
    assert cli.main(["kg", "dependencies", "cache-policy"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
    assert not graph.exists()


def test_dependencies_mark_incomplete_quotes_and_commands(graph, capsys):
    with sqlite3.connect(graph) as db:
        db.execute("UPDATE entities SET description=? WHERE id=1", ("A" * 1500,))
        db.execute("UPDATE properties SET value=? WHERE key='test'", ("test " * 200,))
    result = _report(capsys)
    assert result["root"]["description"].endswith("...")
    tests = next(item for item in result["dependencies"] if item["name"] == "cache-tests")
    assert tests["properties"]["test"].endswith("...")
    assert result["truncated"]
