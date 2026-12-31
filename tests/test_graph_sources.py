"""Evidence links and retraction, driven through the writers that ship."""

import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys

import pytest

from agam import cli, graph_cli
from agam.hooks import graph_recall
from agam.tools import apply_proposals, graph_sources, knowledge_graph
from tests.test_watchdog_inner import _load_inner

ROOT = pathlib.Path(__file__).resolve().parents[1]
TABLES = {"fact_sources", "withdrawn_sessions", "markdown_sources"}


@pytest.fixture
def kg(tmp_path, monkeypatch):
    path = tmp_path / "knowledge" / "graph.db"
    path.parent.mkdir()
    # The shipped schema has none of the new tables, exactly like an old graph.
    with sqlite3.connect(path) as db:
        db.executescript((ROOT / "knowledge/graph-schema.sql").read_text())
        assert not TABLES & {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
    monkeypatch.setenv("AGAM_KG_PATH", str(path))
    monkeypatch.setattr(knowledge_graph, "DB_PATH", path)
    return path


@pytest.fixture
def home(tmp_path):
    (tmp_path / "AGAM.md").write_text("# Agam\n\n## What I've Learned\n\n")
    (tmp_path / "THISAI.md").write_text("# Thisai\n\n### Foo\nBody.\n")
    (tmp_path / "SUVADU.md").write_text("# Suvadu\n")
    return tmp_path


def _files(home):
    return {name: (home / name).read_text() for name in ("AGAM.md", "THISAI.md", "SUVADU.md")}


def _apply(home, kg, monkeypatch, session, *titles, agent="claude", **extra):
    monkeypatch.setattr(apply_proposals, "SOURCE_AGENT", agent)
    monkeypatch.setattr(apply_proposals, "SOURCE_SESSION", session)
    proposals = {"lesson": [{"title": t, "body": f"Body of {t}."} for t in titles], **extra}
    return apply_proposals.apply_proposals(
        proposals, agam_md=home / "AGAM.md", thisai_md=home / "THISAI.md",
        suvadu_md=home / "SUVADU.md", memory_dir=home / "memory", kg_path=kg,
    )


def _status(kg, name):
    with sqlite3.connect(kg) as db:
        return dict(db.execute(
            """SELECT p.key,p.value FROM properties p JOIN entities e ON e.id=p.entity_id
               WHERE e.name=? AND p.key IN ('status','obsoleted-at','obsolete-reason')""", (name,)))


def _sources(kg, name):
    with sqlite3.connect(kg) as db:
        return {(agent, session): bool(withdrawn) for agent, session, withdrawn in db.execute(
            """SELECT f.agent,f.session_id,f.withdrawn_at FROM fact_sources f
               JOIN entities e ON e.id=f.entity_id WHERE e.name=?""", (name,))}


def test_a_fact_with_one_source_closes_and_leaves_recall(home, kg, monkeypatch, capsys):
    _apply(home, kg, monkeypatch, "s1", "Only Here")
    assert cli.main(["kg", "retract", "--agent", "claude", "--session", "s1"]) == 0
    output = capsys.readouterr().out
    assert "only-here" in output and "AGAM.md: Only Here" in output
    assert "Codex stores keep these facts until you publish" in output
    assert _status(kg, "only-here")["obsolete-reason"] == "source-withdrawn"
    monkeypatch.setattr(graph_recall, "DB_PATH", str(kg))
    monkeypatch.setattr(graph_recall, "_LEGACY_ACTIVE", True)
    assert not graph_recall.search_graph(["only-here"])[0]
    monkeypatch.setenv("AGAM_INCLUDE_OBSOLETE", "1")
    assert graph_recall.search_graph(["only-here"])[0]
    assert "Body of Only Here" in (home / "AGAM.md").read_text()


def test_a_second_source_keeps_the_fact_until_it_is_withdrawn_too(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "Shared")
    _apply(home, kg, monkeypatch, "s1", "Shared", agent="cursor")
    result = graph_cli.withdraw_session("claude", "s1")
    assert (result["status"], result["closed"], result["kept"]) == ("withdrawn", [], 1)
    assert not _status(kg, "shared")
    assert graph_cli.withdraw_session("cursor", "s1")["closed"] == ["shared"]


def test_a_fact_from_before_tracking_is_never_closed(home, kg, monkeypatch):
    with sqlite3.connect(kg) as db:
        db.execute("INSERT INTO entities(name,type,description,created,updated) "
                   "VALUES('old-fact','lesson','x','2026-01-01','2026-01-01')")
    _apply(home, kg, monkeypatch, "s1", "Old fact")
    assert _sources(kg, "old-fact") == {("claude", "s1"): False, ("pre-tracking", ""): False}
    assert graph_cli.withdraw_session("claude", "s1")["closed"] == []
    assert not _status(kg, "old-fact")


@pytest.mark.parametrize("writer", ["manual", "unidentified"])
def test_a_statement_without_a_session_survives_retraction(home, kg, monkeypatch, writer):
    _apply(home, kg, monkeypatch, "s1", "Kept")
    if writer == "manual":
        knowledge_graph.write_graph(kg, [{"name": "kept", "type": "lesson"}], [])
    else:
        _apply(home, kg, monkeypatch, "unknown", "Kept")
    assert graph_cli.withdraw_session("claude", "s1")["closed"] == []


@pytest.mark.parametrize("agent,session", [
    ("claude", ""), ("claude", "unknown"), ("cursor", "cursor-unknown"),
    ("pre-tracking", "s"), ("unknown", "s"), ("claude", None),
])
def test_placeholder_ids_cannot_be_withdrawn(home, kg, monkeypatch, agent, session):
    _apply(home, kg, monkeypatch, "unknown", "Kept")
    assert graph_cli.withdraw_session(agent, session) == {"status": "invalid", "closed": []}
    assert not _status(kg, "kept")


def test_a_later_batch_from_a_withdrawn_session_is_refused_whole(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "First")
    graph_cli.withdraw_session("claude", "s1")
    before, status = _files(home), _status(kg, "first")
    result = _apply(
        home, kg, monkeypatch, "s1", "First", "Second",
        thisai_projects=[{"name": "Foo", "note": "n"}],
        memory=[{"filename": "m.md", "type": "project", "content": "c"}],
        obsolete=[{"name": "first", "reason": "r"}],
    )
    assert result["refused"] == "source-withdrawn" and not result["lessons"]
    assert _files(home) == before and _status(kg, "first") == status
    assert not (home / "memory").exists()
    with sqlite3.connect(kg) as db:
        assert not db.execute("SELECT 1 FROM entities WHERE name='second'").fetchone()
        assert db.execute("SELECT title FROM markdown_sources").fetchall() == [("First",)]


def test_a_withdrawal_between_the_claim_and_the_write_refuses_the_batch(home, kg, monkeypatch):
    before, claim = _files(home), apply_proposals.claim_markdown

    def claim_then_withdraw(*args):
        claimed = claim(*args)
        assert graph_cli.withdraw_session("claude", "s1")["status"] == "withdrawn"
        return claimed

    monkeypatch.setattr(apply_proposals, "claim_markdown", claim_then_withdraw)
    assert _apply(home, kg, monkeypatch, "s1", "Raced")["refused"] == "source-withdrawn"
    assert _files(home) == before


def test_another_session_reopens_only_our_closure(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "Again")
    graph_cli.withdraw_session("claude", "s1")
    _apply(home, kg, monkeypatch, "s2", "Again")
    assert not _status(kg, "again")
    # The new source is now the only one, so it closes and reopens the same way.
    assert graph_cli.withdraw_session("claude", "s2")["closed"] == ["again"]
    _apply(home, kg, monkeypatch, "s3", "Again")
    assert not _status(kg, "again")


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("command", [
    ["obsolete", "mine"], ["kg", "prop", "mine", "status", "obsolete"],
])
def test_a_users_own_obsolete_is_never_reversed(home, kg, monkeypatch, when, command):
    _apply(home, kg, monkeypatch, "s1", "Mine")
    if when == "before":
        assert cli.main(command) == 0
        assert graph_cli.withdraw_session("claude", "s1")["closed"] == []
    else:
        graph_cli.withdraw_session("claude", "s1")
        assert cli.main(command) == 0
    _apply(home, kg, monkeypatch, "s2", "Mine")
    assert _status(kg, "mine")["status"] == "obsolete"


def test_retraction_can_repeat_without_reclosing(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "Once")
    first = graph_cli.withdraw_session("claude", "s1")
    status = _status(kg, "once")
    second = graph_cli.withdraw_session("claude", "s1")
    assert (first["closed"], second["closed"]) == (["once"], [])
    assert second["status"] == "withdrawn" and second["markdown"] == first["markdown"]
    assert _status(kg, "once") == status


def test_retraction_effects_remain_inspectable_after_retry(home, kg, monkeypatch):
    knowledge_graph.write_graph(kg, [{"name": "revised", "type": "lesson", "description": "Manual."}], [])
    _apply(home, kg, monkeypatch, "s1", "Once", "Shared", "Revised")
    _apply(home, kg, monkeypatch, "s2", "Shared")
    for _ in range(2):
        graph_cli.withdraw_session("claude", "s1")
        with sqlite3.connect(kg) as db:
            assert dict(db.execute("""SELECT e.name, w.effect FROM withdrawal_effects w
                                      JOIN entities e ON e.id=w.entity_id
                                      WHERE agent='claude' AND session_id='s1'""")) == {
                "once": "closed", "shared": "retained", "revised": "restored",
            }


def test_a_crash_during_retraction_leaves_nothing_half_done(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "Atomic")
    with sqlite3.connect(kg) as db:
        db.execute("CREATE TRIGGER stop BEFORE INSERT ON properties WHEN NEW.key='status' "
                   "BEGIN SELECT RAISE(ABORT,'crash'); END")
    result = graph_cli.withdraw_session("claude", "s1")
    assert (result["status"], result["closed"]) == ("failed", [])
    assert cli.main(["kg", "retract", "--agent", "claude", "--session", "s1"]) == 1
    assert _sources(kg, "atomic") == {("claude", "s1"): False}
    with sqlite3.connect(kg) as db:
        assert not db.execute("SELECT 1 FROM withdrawn_sessions").fetchone()
        assert not db.execute("SELECT 1 FROM withdrawal_effects").fetchone()
        db.execute("DROP TRIGGER stop")
    assert graph_cli.withdraw_session("claude", "s1")["closed"] == ["atomic"]


def test_a_crash_after_the_markdown_write_still_lists_the_title(home, kg, monkeypatch):
    class Killed(BaseException):
        pass

    def die(*_):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(apply_proposals, "_append_suvadu", die)
        with pytest.raises(Killed):
            _apply(home, kg, monkeypatch, "s1", "Half")
    assert "Body of Half" in (home / "AGAM.md").read_text()
    result = graph_cli.withdraw_session("claude", "s1")
    assert result["markdown"] == [{"file": "AGAM.md", "title": "Half"}]
    with sqlite3.connect(kg) as db:
        assert not db.execute("SELECT 1 FROM entities").fetchone()


def test_only_written_markdown_is_listed(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", thisai_projects=[
        {"name": "Foo", "note": "n"}, {"name": "No Such Section", "note": "n"}])
    result = graph_cli.withdraw_session("claude", "s1")
    assert result["markdown"] == [{"file": "THISAI.md", "title": "Foo"}]


def test_an_unusable_graph_stops_the_batch_before_any_write(home, kg, monkeypatch):
    kg.write_bytes(b"not a database" * 100)
    before = _files(home)
    with pytest.raises(apply_proposals.ApplyError, match="withdrawn"):
        _apply(home, kg, monkeypatch, "s1", "Unchecked")
    assert _files(home) == before
    assert graph_cli.withdraw_session("claude", "s1")["status"] == "failed"
    # Without a session there is nothing to check, so learning continues as before.
    assert _apply(home, kg, monkeypatch, "", "Unsourced")["lessons"] == 1


def test_missing_graph_is_reported(kg, capsys):
    kg.unlink()
    assert graph_cli.withdraw_session("claude", "s1") == {"status": "missing", "closed": []}
    assert cli.main(["kg", "retract", "--agent", "claude", "--session", "s1"]) == 1
    assert not kg.exists()


def test_an_unreadable_graph_directory_is_a_failure_not_missing(kg, monkeypatch):
    def denied(*_, **__):
        raise PermissionError("denied")

    monkeypatch.setattr(pathlib.Path, "exists", denied)
    assert graph_cli.withdraw_session("claude", "s1")["status"] == "failed"


def test_scoped_recall_cannot_retract(kg, monkeypatch, history):
    before = kg.read_bytes()
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    assert cli.main(["kg", "retract", "--agent", "claude", "--session", "s1"]) == 1
    assert cli.main(["history", "retract", "--agent", "claude", "--session", "s1",
                     "--root", str(history[0]), "--cwd", str(history[1])]) == 1
    assert graph_cli.withdraw_session("claude", "s1")["status"] == "failed"
    assert kg.read_bytes() == before


def test_merge_keeps_the_evidence_of_both_facts(home, kg, monkeypatch):
    _apply(home, kg, monkeypatch, "s1", "Left", "Alone")
    _apply(home, kg, monkeypatch, "s2", "Right")
    knowledge_graph.write_graph(kg, [], [])
    with sqlite3.connect(kg) as db:
        db.execute("INSERT INTO entities(name,type,description,created,updated) "
                   "VALUES('untracked','lesson','','2026','2026')")
    for source, target in (("right", "left"), ("untracked", "alone")):
        assert cli.main(["kg", "merge", source, target]) == 0
    assert graph_cli.withdraw_session("claude", "s1")["closed"] == []
    assert graph_cli.withdraw_session("claude", "s2")["closed"] == ["left"]


# ---- The Stop hook ----

def _stop(kg, tmp_path, session, *, agent=None, transcript=True, **env):
    """Run the shipped hook file. The transcript names one project."""
    transcripts = tmp_path / "sessions"
    transcripts.mkdir(exist_ok=True)
    path = transcripts / f"{session}.jsonl"
    path.write_text('{"type":"user"}\n' * 3 + '"/work/alpha/main.py"\n')
    (tmp_path / "tmp").mkdir(exist_ok=True)
    payload = {"session_id": session, "hook_event_name": "Stop"}
    if transcript:
        payload["transcript_path"] = str(path)
    if agent:
        payload["agent"] = agent
    result = subprocess.run(
        [sys.executable, str(ROOT / "src/agam/hooks/graph_update.py")],
        input=json.dumps(payload), text=True, capture_output=True, timeout=30,
        env={**os.environ, "AGAM_KG_PATH": str(kg), "AGAM_HOST_CODING_DIR": "/work",
             "AGAM_SESSIONS_DIR": str(transcripts), "AGAM_VAULT_DIR": str(tmp_path / "none"),
             "TMPDIR": str(tmp_path / "tmp"), **env},
    )
    assert result.returncode == 0, result.stderr


def test_claude_stop_hook_links_the_session_without_an_agent_field(kg, tmp_path):
    _stop(kg, tmp_path, "s1", AGAM_RECALL_AGENT="claude")
    assert _sources(kg, "alpha") == {("claude", "s1"): False}


@pytest.fixture
def endpoints(kg):
    knowledge_graph.write_graph(kg, [
        {"name": "user", "type": "user"}, {"name": "alpha", "type": "project"},
    ], [])
    return kg


def test_stop_relationship_has_its_own_sources_and_review_lifecycle(endpoints, tmp_path, monkeypatch):
    kg = endpoints
    monkeypatch.setattr(graph_recall, "DB_PATH", str(kg))
    monkeypatch.setattr(graph_recall, "_LEGACY_ACTIVE", True)
    monkeypatch.setenv("AGAM_HUB_ENTITIES", "other")
    _stop(kg, tmp_path, "s1", agent="claude")
    _stop(kg, tmp_path, "s2", agent="cursor")
    graph_sources.withdraw(kg, "claude", "s1")
    with sqlite3.connect(kg) as db:
        assert not graph_sources.relationships_for_review(db)
        assert graph_recall.search_graph(["alpha"])[1]
        graph_sources.withdraw(kg, "cursor", "s2")
        assert graph_sources.relationships_for_review(db, ("cursor", "s2")) == [
            {"source": "user", "relation": "works-on", "target": "alpha"}
        ]
        assert not graph_sources.relationships_for_review(db, ("cursor", "other"))
        assert db.execute("SELECT COUNT(*) FROM relationships").fetchone() == (1,)
        assert not graph_recall.search_graph(["alpha"])[1]
        _stop(kg, tmp_path, "s3", agent="cursor")
        assert not graph_sources.relationships_for_review(db)
        assert graph_recall.search_graph(["alpha"])[1]


@pytest.mark.parametrize("kind", ["old", "manual", "import", "merged"])
def test_manual_relationship_support_is_permanent(endpoints, tmp_path, kind):
    kg = endpoints
    if kind == "old":
        with sqlite3.connect(kg) as db:
            db.execute("INSERT INTO relationships(source_id,target_id,relation,created) VALUES(1,2,'works-on','t')")
    _stop(kg, tmp_path, "s1", agent="claude")
    if kind == "manual":
        knowledge_graph.relate_cmd("user", "works-on", "alpha")
    if kind == "import":
        knowledge_graph.write_graph(kg, [], [{"source": "user", "target": "alpha", "relation": "works-on"}])
    if kind == "merged":
        knowledge_graph.entity_cmd("before-alpha", "project", "")
        knowledge_graph.relate_cmd("user", "works-on", "before-alpha")
        knowledge_graph.merge_cmd("before-alpha", "alpha")
    graph_sources.withdraw(kg, "claude", "s1")
    with sqlite3.connect(kg) as db:
        assert not graph_sources.relationships_for_review(db)
        assert db.execute("SELECT COUNT(*) FROM relationships").fetchone() == (1,)


def test_unidentified_client_is_not_credited_to_claude(kg, tmp_path):
    _stop(kg, tmp_path, "s1")
    assert _sources(kg, "alpha") == {("pre-tracking", ""): False}


def test_name_only_sighting_cannot_restore_withdrawn_text(home, kg, tmp_path, monkeypatch):
    _apply(home, kg, monkeypatch, "secret", "Alpha")
    assert graph_cli.withdraw_session("claude", "secret")["closed"] == ["alpha"]
    _stop(kg, tmp_path, "other", agent="cursor")
    assert _status(kg, "alpha")["status"] == "obsolete"


def test_stop_hook_refuses_a_withdrawn_session_and_another_reopens(kg, tmp_path):
    _stop(kg, tmp_path, "s1", agent="cursor")
    assert graph_cli.withdraw_session("cursor", "s1")["closed"] == ["alpha"]
    (tmp_path / "tmp" / "graph-update-s1").unlink()  # The once-per-session flag expires.
    with sqlite3.connect(kg) as db:
        before = list(db.iterdump())
    _stop(kg, tmp_path, "s1", agent="cursor")
    with sqlite3.connect(kg) as db:
        assert list(db.iterdump()) == before
    _stop(kg, tmp_path, "s2", agent="cursor")
    assert not _status(kg, "alpha")


def test_fallback_transcript_is_credited_to_its_own_session(kg, tmp_path):
    _stop(kg, tmp_path, "s1", agent="claude", transcript=False)
    assert _sources(kg, "alpha") == {("claude", "s1"): False}
    transcripts = tmp_path / "sessions"
    result = subprocess.run(
        [sys.executable, str(ROOT / "src/agam/hooks/graph_update.py")],
        input=json.dumps({"session_id": "other", "agent": "claude"}), text=True,
        capture_output=True, timeout=30,
        env={**os.environ, "AGAM_KG_PATH": str(kg), "AGAM_HOST_CODING_DIR": "/work",
             "AGAM_SESSIONS_DIR": str(transcripts), "AGAM_VAULT_DIR": str(tmp_path / "none"),
             "TMPDIR": str(tmp_path / "tmp")},
    )
    assert result.returncode == 0, result.stderr
    assert _sources(kg, "alpha") == {("claude", "s1"): False}


# ---- The watchdog ----

def _watchdog(tmp_path, monkeypatch, kg, *, on_model=lambda: None):
    monkeypatch.setenv("AGAM_HOME", str(tmp_path / "watchdog"))
    (tmp_path / "watchdog").mkdir(exist_ok=True)
    monkeypatch.setenv("AGAM_WORK_LOG", str(tmp_path / "work-log.md"))
    monkeypatch.setenv("AGAM_PROMPTS_DIR", str(ROOT / "prompts"))
    monkeypatch.setenv("AGAM_KG_PATH", str(kg))
    monkeypatch.setenv("AGAM_HOOKS_DIR", str(tmp_path / "no-hooks"))
    inner = _load_inner()
    transcript = tmp_path / "chat.jsonl"
    transcript.write_text("{}\n")
    monkeypatch.setattr(inner, "_slice_transcript_for_sonnet", lambda path, since, sid: (path, 0, 0))
    calls = []

    def model(prompt, *, model, **_):
        import re
        on_model()
        calls.append(model)
        if "haiku" in model:
            path = max(pathlib.Path(inner.tempfile.gettempdir()).glob("work-log-entry-s1-*.md"),
                       key=os.path.getmtime)
            path.write_text("Worked on it.")
        else:
            path = pathlib.Path(re.search(r"(/\S+proposals\S*\.json)", prompt).group(1))
            path.write_text(json.dumps({"lesson": [{"title": "T", "body": "b"}]}))
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    monkeypatch.setattr(inner, "run_claude", model)
    seen = []

    def run(args, **kwargs):
        seen.append(kwargs.get("env", {}))
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    monkeypatch.setattr(inner.subprocess, "run", run)
    monkeypatch.setattr(inner.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(inner.sys, "stdin", io.StringIO(json.dumps(
        {"session_id": "s1", "transcript_path": str(transcript), "cwd": "/w/proj", "agent": "claude"})))
    return inner.main(), calls, seen


def test_watchdog_passes_the_session_and_records_its_work_log(tmp_path, monkeypatch, kg):
    code, calls, seen = _watchdog(tmp_path, monkeypatch, kg)
    assert code == 0 and len(calls) == 2
    assert (seen[-1]["AGAM_SOURCE_AGENT"], seen[-1]["AGAM_SOURCE_SESSION"]) == ("claude", "s1")
    (entry,) = graph_cli.withdraw_session("claude", "s1")["markdown"]
    assert entry["file"] == "work-log.md" and entry["title"].endswith("| proj")


def test_watchdog_consumes_a_withdrawn_entry_without_calling_a_model(tmp_path, monkeypatch, kg):
    graph_cli.withdraw_session("claude", "s1")
    code, calls, seen = _watchdog(tmp_path, monkeypatch, kg)
    assert (code, calls, seen) == (0, [], [])
    assert not (tmp_path / "work-log.md").exists()


def test_watchdog_rechecks_after_the_model_returns(tmp_path, monkeypatch, kg):
    code, calls, _ = _watchdog(
        tmp_path, monkeypatch, kg, on_model=lambda: graph_cli.withdraw_session("claude", "s1"))
    assert code == 0 and len(calls) == 1
    assert not (tmp_path / "work-log.md").exists()


def test_watchdog_retries_when_the_graph_cannot_answer(tmp_path, monkeypatch, kg):
    kg.write_bytes(b"not a database" * 100)
    code, calls, _ = _watchdog(tmp_path, monkeypatch, kg)
    assert (code, calls) == (1, [])


def test_standalone_tools_run_isolated(tmp_path, kg):
    """`agam kg` runs the tool with -I, which hides sibling modules by default."""
    assert cli.main(["kg", "entity", "Thing", "tool", "x"]) == 0
    assert _sources(kg, "thing") == {("pre-tracking", ""): False}
