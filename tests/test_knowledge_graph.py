"""Tests for the ported knowledge_graph.py tool.

All tests operate on a tempdir-backed DB via AGAM_KG_PATH redirection.
The real DB at ~/.claude/knowledge/graph.db must never be touched.
"""

import os
import pathlib
import sqlite3
import subprocess

import pytest

TOOL = (
    pathlib.Path(__file__).resolve().parent.parent
    / "src"
    / "agam"
    / "tools"
    / "knowledge_graph.py"
)
SCHEMA = (
    pathlib.Path(__file__).resolve().parent.parent
    / "knowledge"
    / "graph-schema.sql"
)


@pytest.fixture
def kg_db(tmp_path):
    """Fresh DB with Agam schema applied, pointed at by AGAM_KG_PATH."""
    db = tmp_path / "g.db"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA.read_text())
    conn.commit()
    conn.close()
    return db


def _run(db_path, *args, input_text=None):
    """Exercise the shipped PEP 723 script exactly as installed."""
    env = {**os.environ, "AGAM_KG_PATH": str(db_path)}
    return subprocess.run(
        ["uv", "run", "--script", str(TOOL), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        input=input_text,
    )


# ---- core CRUD + query ----------------------------------------------------


def test_fresh_graph_and_indexes_follow_entity_lifecycle(tmp_path):
    graph = tmp_path / "fresh.db"
    for args in (
        ("entity", "demo", "tool", "oldword"),
        ("entity", "other", "tool", "otherword"),
        ("entity", "demo", "tool", "newword"),
    ):
        result = _run(graph, *args)
        assert result.returncode == 0, result.stderr

    def matches(db, table, token):
        return db.execute(
            f"SELECT name FROM {table} WHERE {table} MATCH ?", (token,)
        ).fetchall()

    tables = ("entities_fts", "entities_fts_v2")
    with sqlite3.connect(graph) as db:
        assert db.execute("SELECT last_referenced FROM entities LIMIT 1").fetchone() == (None,)
        for table in tables:
            assert matches(db, table, "oldword") == []
            assert matches(db, table, "newword") == [("demo",)]

        assert _run(graph, "merge", "demo", "other").returncode == 0
        for table in tables:
            assert matches(db, table, "newword") == []
            assert matches(db, table, "otherword") == [("other",)]

        assert _run(graph, "delete-entity", "other").returncode == 0
        for table in tables:
            assert matches(db, table, "otherword") == []


def test_name_cache_stays_beside_a_symlinked_graph(kg_db, tmp_path):
    link = tmp_path / "link" / "graph.db"
    link.parent.mkdir()
    link.symlink_to(kg_db)

    result = _run(link, "entity", "beta-two", "tool", "x")

    assert result.returncode == 0, result.stderr
    assert "beta-two" in (link.parent / "entity-names.txt").read_text()


def test_get_db_accepts_a_graph_created_after_its_check(tmp_path, monkeypatch):
    from agam.tools import knowledge_graph

    graph = tmp_path / "graph.db"

    def create_first():
        with sqlite3.connect(graph) as other:
            other.executescript(SCHEMA.read_text())
        other.close()
        return SCHEMA

    monkeypatch.setattr(knowledge_graph, "schema_path", create_first)
    db = knowledge_graph.get_db(graph)
    try:
        assert db.execute("SELECT COUNT(*) FROM entities").fetchone() == (0,)
        assert not db.in_transaction
    finally:
        db.close()


def test_entity_add_then_query(kg_db):
    r = _run(kg_db, "entity", "voice-fnol-poc", "project", "Voice-driven claim intake")
    assert r.returncode == 0, r.stderr
    r = _run(kg_db, "query", "voice-fnol-poc")
    assert r.returncode == 0
    assert "voice-fnol-poc" in r.stdout.lower()


def test_relate_then_traverse(kg_db):
    _run(kg_db, "entity", "a", "concept", "alpha")
    _run(kg_db, "entity", "b", "concept", "beta")
    r = _run(kg_db, "relate", "a", "links-to", "b")
    assert r.returncode == 0, r.stderr
    r = _run(kg_db, "traverse", "a", "2")
    assert r.returncode == 0
    assert "b" in r.stdout.lower()


def test_traverse_and_dot_keep_directed_edges_and_limit_depth(kg_db):
    for name in ("a", "b", "c", "d"):
        assert _run(kg_db, "entity", name, "concept", name).returncode == 0
    for source, target in (("a", "b"), ("b", "c"), ("c", "d")):
        assert _run(kg_db, "relate", source, "links", target, "0.5").returncode == 0

    walk = _run(kg_db, "traverse", "b", "1")
    assert walk.returncode == 0, walk.stderr
    assert walk.stdout.count("--[links]-->") == 3
    assert "a --[links]--> b [0.5]" in walk.stdout
    assert "Nodes visited: 3, Edges: 3" in walk.stdout
    ego = _run(kg_db, "dot", "b")
    assert ego.returncode == 0, ego.stderr
    assert "a -->|links| b" in ego.stdout and "b -->|links| c" in ego.stdout
    assert ego.stdout.count("b[b]") == 1 and "d[d]" not in ego.stdout
    assert "c -->|links| d" in _run(kg_db, "dot").stdout


def test_search_fts(kg_db):
    _run(kg_db, "entity", "redis", "tech", "In-memory data store")
    r = _run(kg_db, "search", "in-memory")
    assert r.returncode == 0
    assert "redis" in r.stdout.lower()


def test_stats_empty_db(kg_db):
    r = _run(kg_db, "stats")
    assert r.returncode == 0
    assert r.stdout.strip() != ""


# ---- redirection invariance ----------------------------------------------


def test_agam_kg_path_redirects(tmp_path):
    """AGAM_KG_PATH actually reroutes writes to the tempdir DB."""
    db = tmp_path / "custom.db"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA.read_text())
    conn.commit()
    conn.close()

    r = _run(db, "entity", "sentinel", "test", "redirect check")
    assert r.returncode == 0, r.stderr

    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT name FROM entities WHERE name = 'sentinel'"
    ).fetchall()
    conn.close()
    assert rows == [("sentinel",)]


# ---- edge cases spotted during the port ----------------------------------


def test_relate_nonexistent_entity_fails(kg_db):
    """relate should fail loudly when an endpoint does not exist."""
    _run(kg_db, "entity", "only-one", "concept", "lonely")
    r = _run(kg_db, "relate", "only-one", "links-to", "does-not-exist")
    assert r.returncode != 0
    assert "not found" in r.stdout.lower() or "not found" in r.stderr.lower()


def test_traverse_depth_zero(kg_db):
    """Depth 0 on an isolated node should emit the no-connections message."""
    _run(kg_db, "entity", "island", "concept", "no neighbors")
    r = _run(kg_db, "traverse", "island", "0")
    assert r.returncode == 0
    assert "no connections" in r.stdout.lower()


def test_path_between_unconnected_entities(kg_db):
    """Disconnected components produce a clean no-path message."""
    _run(kg_db, "entity", "x", "concept", "x")
    _run(kg_db, "entity", "y", "concept", "y")
    _run(kg_db, "entity", "x2", "concept", "x2")
    _run(kg_db, "entity", "y2", "concept", "y2")
    _run(kg_db, "relate", "x", "links-to", "x2")
    _run(kg_db, "relate", "y", "links-to", "y2")
    r = _run(kg_db, "path", "x", "y")
    assert r.returncode == 0
    assert "no path" in r.stdout.lower()


def test_entity_update_then_requery(kg_db):
    """Re-adding an entity should update, not duplicate, and stay queryable."""
    _run(kg_db, "entity", "evolving", "concept", "first take")
    r = _run(kg_db, "entity", "evolving", "concept", "second take")
    assert r.returncode == 0
    assert "updated" in r.stdout.lower()

    r = _run(kg_db, "query", "evolving")
    assert r.returncode == 0
    assert "second take" in r.stdout
