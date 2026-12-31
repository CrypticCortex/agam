"""Retraction survives restart and compares actual verified projections."""

import json
import sqlite3
from pathlib import Path

import pytest

from agam import cli, graph_cli
from agam.tools import graph_sources
from tests.test_graph_recall import _refresh_manifest, scoped_graph_env  # noqa: F401
from tests import test_graph_sources
from tests.test_graph_sources import _apply

kg, home = test_graph_sources.kg, test_graph_sources.home


def report(capsys, session="bad"):
    assert cli.main(["kg", "impact", "--agent", "claude", "--session", session]) == 0
    return json.loads(capsys.readouterr().out)


def test_impact_tracks_withdrawn_and_restored_facts_and_markdown(kg, home, monkeypatch, capsys):
    _apply(home, kg, monkeypatch, "bad", "Closed")
    with sqlite3.connect(kg) as db:
        row = db.execute("INSERT INTO entities(name,type,description,created,updated) VALUES('shared','lesson','new','t','t')")
        graph_sources.record_source(db, row.lastrowid, ("claude", "good"), existed=False, description="old")
        graph_sources.record_source(db, row.lastrowid, ("claude", "bad"), existed=True, description="new")
    assert graph_cli.withdraw_session("claude", "bad")["status"] == "withdrawn"
    first = report(capsys)
    assert first["publication"] == "unpublished"
    assert {f["name"]: f["effect"] for f in first["facts"]} == {"closed": "closed", "shared": "restored"}
    assert first["markdown"][0]["title"] == "Closed" and first["markdown"][0]["review"]
    graph_cli.withdraw_session("claude", "bad")
    assert report(capsys) == first
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    assert cli.main(["kg", "impact", "--agent", "claude", "--session", "bad"]) == 1
    assert "shared" not in capsys.readouterr().out


def test_impact_does_not_mistake_integrity_for_freshness(kg_env, monkeypatch, tmp_path, capsys):
    env, store, _ = kg_env
    root = Path(env["AGAM_DATA_HOME"])
    monkeypatch.setenv("AGAM_DATA_HOME", str(root))
    private = tmp_path / "operator.db"
    monkeypatch.setenv("AGAM_KG_PATH", str(private))
    with sqlite3.connect(store) as db:
        db.execute("INSERT INTO entities(name,type,description,created,updated) VALUES('old','lesson','body','t','t')")
        with sqlite3.connect(private) as copy:
            db.commit()
            db.backup(copy)
            graph_sources.record_source(copy, 1, ("claude", "bad"), existed=False, description="body")
    _refresh_manifest(env)
    assert graph_cli.withdraw_session("claude", "bad")["impact"]["facts"][0]["publication"] == "stale"
    actual = report(capsys)
    assert actual["version"] == "v-test" and actual["facts"][0]["publication"] == "stale"
    with sqlite3.connect(store) as db:
        db.execute("INSERT INTO properties(entity_id,key,value,updated) VALUES(1,'status','obsolete','t')")
    assert report(capsys)["publication"] == "unknown"
    _refresh_manifest(env)
    assert report(capsys)["facts"][0]["publication"] == "matches"


def test_impact_checks_generated_markdown_revision_without_rewriting_it(kg, home, monkeypatch, capsys):
    monkeypatch.setenv("AGAM_HOME", str(home))
    _apply(home, kg, monkeypatch, "bad", "Warning")
    graph_cli.withdraw_session("claude", "bad")
    assert report(capsys)["markdown"][0]["revision"] == "unchanged"
    path = home / "AGAM.md"
    changed = path.read_text() + "Human annotation\n"
    path.write_text(changed)
    assert report(capsys)["markdown"][0]["revision"] == "changed"
    assert path.read_text() == changed


@pytest.mark.parametrize("staging_support", ["original", "missing", "divergent"])
def test_republication_uses_only_operator_edge_support(tmp_path, staging_support):
    from agam.knowledge_classifier import classify_graph, sha256_file
    from agam.knowledge_materializer import materialize_graph
    from agam.vault_registry import initialize_registry
    from tests.test_dynamic_materializer import _Runner
    from tests.test_knowledge_materializer import _seed_source, SCHEMA

    registry = tmp_path / "scopes/registry.json"
    first, second = initialize_registry(registry, guidance_name="Craft", solutions_name="Fix").active
    source, staging = tmp_path / "source.db", tmp_path / "staging.db"
    _seed_source(source)
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE relationship_sources(relationship_id INTEGER, withdrawn_at TEXT)")
        db.executemany("INSERT INTO relationship_sources VALUES(?,?)",
                       [(21, "t"), (22, "t"), (22, None), (24, "t")])
        routes = {name: first.id if i < 4 else second.id for i, name in db.execute("SELECT id,name FROM entities")}
    classified = classify_graph(source, staging, _Runner(routes), registry_path=registry)
    # The staging seal covers the graph and routing decisions, not private metadata.
    with sqlite3.connect(staging) as db:
        if staging_support == "missing":
            db.execute("DROP TABLE relationship_sources")
        elif staging_support == "divergent":
            db.execute("UPDATE relationship_sources SET withdrawn_at=CASE WHEN relationship_id=22 THEN 't' END")
    summary = materialize_graph(source, staging, registry.parent, SCHEMA, registry_path=registry,
                                source_sha256=classified.source_sha256,
                                source_snapshot_sha256=classified.source_snapshot_sha256,
                                staging_sha256=sha256_file(staging))
    # 21 and 24 lost all support, 22 has another source, 23 predates tracking.
    for vault, retained in [(first, 22), (second, 23)]:
        with sqlite3.connect(registry.parent / vault.id / summary.version / "graph.db") as target:
            assert target.execute("SELECT id FROM relationships ORDER BY id").fetchall() == [(retained,)]


def test_republished_vault_matches_restored_wording_after_classifier_label(tmp_path, monkeypatch, capsys):
    from agam.knowledge_classifier import classify_graph
    from agam.knowledge_materializer import materialize_graph
    from agam.vault_registry import initialize_registry
    from tests.test_dynamic_materializer import _graph, _Runner
    from tests.test_knowledge_materializer import SCHEMA

    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path))
    registry = tmp_path / "knowledge/scopes/registry.json"
    guidance = initialize_registry(registry, guidance_name="Craft", solutions_name="Fix").active[0]
    graph = _graph(tmp_path / "graph.db")
    monkeypatch.setenv("AGAM_KG_PATH", str(graph))
    with sqlite3.connect(graph) as db:
        graph_sources.record_source(db, 1, ("claude", "good"), existed=False, description="original")
        graph_sources.record_source(db, 1, ("claude", "bad"), existed=True,
                                    description="synthetic content for craft-note")

    def publish(version):
        source = tmp_path / f"{version}.db"
        stage = tmp_path / f"{version}-stage.db"
        with sqlite3.connect(graph) as db, sqlite3.connect(source) as clone:
            db.backup(clone)
        runner = _Runner(dict.fromkeys(("craft-note", "repair-note", "project-note"), guidance.id))
        classified = classify_graph(source, stage, runner, registry_path=registry)
        materialize_graph(source, stage, registry.parent, SCHEMA, registry_path=registry, version=version,
                          source_sha256=classified.source_sha256,
                          source_snapshot_sha256=classified.source_snapshot_sha256,
                          staging_sha256=classified.staging_sha256)

    publish("before")
    graph_cli.withdraw_session("claude", "bad")
    assert report(capsys)["facts"][0]["publication"] == "stale"
    publish("after")
    item = report(capsys)["facts"][0]
    assert item["effect"] == "restored" and item["publication"] == "matches"


def test_impact_cannot_compare_a_different_home(kg, home, monkeypatch, capsys):
    _apply(home, kg, monkeypatch, "bad", "Warning")
    graph_cli.withdraw_session("claude", "bad")
    other = home / "another"
    other.mkdir()
    (other / "AGAM.md").write_bytes((home / "AGAM.md").read_bytes())
    monkeypatch.setenv("AGAM_HOME", str(other))
    assert report(capsys)["markdown"][0]["revision"] == "unknown"


def test_impact_claims_no_version_on_missing_or_unwithdrawn_evidence(kg, home, monkeypatch, capsys):
    _apply(home, kg, monkeypatch, "current", "Active")
    assert cli.main(["kg", "impact", "--agent", "claude", "--session", "current"]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "not_withdrawn"}
