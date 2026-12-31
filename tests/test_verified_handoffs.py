"""Handoff checks use the receiving checkout, never code execution or untrusted transcripts."""

import json

import pytest

from agam import code_evidence, conversations, work_memory
from tests import test_repo_identity
from tests.test_repo_identity import git, repository

worktree = test_repo_identity.worktree


def capture(history, paths, *, kind="handoff", **kwargs):
    root, project, _ = history
    evidence = code_evidence.anchor(root, agent="claude", cwd=str(project), path=paths, **kwargs)
    text = work_memory.format_note(kind, "PR-42", {
        "State": "Updated", "Next": "Verify", "Open": "none", "Decision": "Pin package", "Evidence": evidence,
    })
    return conversations.capture(root, agent="claude", cwd=str(project), session_id="writer", turn_id="note",
                                 role="assistant", text=text, note=True)


def track(project, name, text):
    path = project / name
    path.write_text(text)
    git(project, "add", name)
    return path


def test_handoff_attestation_follows_all_dirty_files_without_running_git(history, worktree, monkeypatch):
    root, project, _ = history
    (project / "src/app.py").write_text("x = 2")
    track(project, "README", "latest")
    event = capture(history, ["src/app.py", "README"], test_result="passed")
    assert event["status"] == "ready"
    record, = conversations.search(root, agent="codex", event_id=event["event_id"])
    assert record["kind"] == "handoff"
    monkeypatch.setattr(code_evidence, "_git", lambda *args: pytest.fail("resume invoked git"))

    def assess(cwd):
        return code_evidence.assess(root, agent="codex", cwd=str(cwd), record=record)

    same = assess(project)
    assert same["state"] == "unchanged"
    assert same["test_source"] == "reported" and same["test_result"] == "passed"
    other = assess(worktree)
    assert [file["state"] for file in other["files"]] == ["changed", "missing"]
    assert other["test_result"] == "unknown"
    (worktree / "README").write_text("latest")
    (worktree / "src/app.py").write_text("x = 2")
    assert assess(worktree)["test_result"] == "passed"
    conversations.retract(root, agent="claude", cwd=str(project), session_id="writer")
    assert not assess(project)


def test_handoff_owner_must_cover_every_file_on_rebuild(history):
    root, project, config = history
    repository(project)
    track(project, "README", "latest")
    event = capture(history, ["README", "src/app.py"])
    assert event["status"] == "ready"
    config["sources"]["private"] = {"root": str(project / "src"), "writers": ["cursor"]}
    (root / "config.json").write_text(json.dumps(config))
    conversations.rebuild_views(root)
    assert not conversations.search(root, agent="codex", event_id=event["event_id"])
    assert code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"]) == {"status": "denied"}
    with pytest.raises(ValueError):
        capture(history, ["README", "src/app.py"])


def test_bound_paths_and_reject_multi_file_decisions(history):
    _, project, _ = history
    repository(project)
    track(project, "README", "latest")
    for bad in ([], ["README", "README"], ["src/app.py", "../secret"], ["README"] * 5):
        with pytest.raises(ValueError):
            capture(history, bad)
    assert capture(history, ["src/app.py", "README"], kind="decision")["status"] == "denied"


@pytest.mark.parametrize("selector,body,modified", [
    ("json:/packages/node_modules~1example/version", '{"packages":{"node_modules/example":{"version":"1.2"}}}',
     '{"version":"1.2","packages":{"node_modules/example":{"version":"2.0"}}}'),
    ("toml:/project/name", '[project]\nname="value-hidden-from-output"\n', '[project]\nname="another"\n'),
    ("yaml:/steps/0/uses", 'steps:\n  - uses: setup@v1\n', 'steps:\n  - uses: setup@v2\n'),
    ("python:Service.fetch", 'class Service:\n    async def fetch(self): pass\n', 'class Service: pass\n'),
])
def test_selector_ignores_unrelated_edits_but_detects_changed_values(history, selector, body, modified):
    root, project, _ = history
    repository(project)
    file = track(project, "example", body)
    event = capture(history, "example", kind="decision", selector=selector, test_result="failed")
    record, = conversations.search(root, agent="codex", event_id=event["event_id"])
    assert "value-hidden-from-output" not in record["text"]

    def inspect():
        return code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])

    assert inspect()["claim"] == "verified" and inspect()["test_result"] == "failed"
    file.write_text(body + "\n")
    same = code_evidence.assess(root, agent="codex", cwd=str(project), record=record)
    assert same["state"] == "changed" and same["claim"] == "verified" and same["test_result"] == "unknown"
    file.write_text(modified)
    assert inspect()["claim"] == "contradicted"
    file.write_text("[[\n")
    assert inspect()["claim"] == "unknown"


def test_python_claim_never_executes_code_and_refuses_ambiguous_json(history):
    root, project, _ = history
    repository(project)
    forbidden = project / "EXECUTED"
    path = project / "src/app.py"
    path.write_text(f"open({str(forbidden)!r},'w').close()\n")
    event = capture(history, "src/app.py", selector="python:main", expected="absent")
    result = code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])
    assert result["claim"] == "verified" and not forbidden.exists()
    path.write_text('{"value":1, "value":2}')
    with pytest.raises(ValueError):
        capture(history, "src/app.py", selector="json:/value")


def test_user_specified_expected_value_is_never_stored(history):
    root, project, _ = history
    repository(project)
    track(project, "config.json", '{"service":"actual-service"}')
    event = capture(history, "config.json", selector="json:/service", expected="expected-service")
    note, = conversations.search(root, agent="codex", event_id=event["event_id"])
    check = code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])
    assert check["claim"] == "contradicted"
    assert "actual-service" not in str((check, note)) and "expected-service" not in str((check, note))


def test_legacy_single_file_reference_remains_byte_identical(history):
    root, project, _ = history
    repository(project)
    raw = code_evidence.anchor(root, agent="claude", cwd=str(project), path=["src/app.py"])
    fields = ("repo", "path", "source_path", "sha256", "commit")
    assert raw == json.dumps({key: json.loads(raw)[key] for key in fields}, separators=(",", ":"))


def test_assessment_skips_large_files_and_never_claims_the_test_is_current(history):
    root, project, _ = history
    repository(project)
    track(project, "large", "x" * 262145)
    event = capture(history, ["large"], test_result="passed")
    note, = conversations.search(root, agent="codex", event_id=event["event_id"])
    result = code_evidence.assess(root, agent="codex", cwd=str(project), record=note)
    assert result["state"] == "unknown" and result["test_result"] == "unknown"
    result = code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])
    assert result["state"] == "unchanged" and result["test_result"] == "passed"


def test_unsafe_yaml_and_unavailable_parser_are_never_accepted_as_proof(history, monkeypatch):
    import sys
    root, project, _ = history
    repository(project)
    source = track(project, "ci.yml", "on: push")
    event = capture(history, "ci.yml", selector="yaml:/on")
    for bad in ("on: !!python/name:os.system", "on: &copy push\nother: *copy", "on: push\non: pull_request"):
        source.write_text(bad)
        result = code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])
        assert result["claim"] == "unknown"
    source.write_text("on: push")
    monkeypatch.setitem(sys.modules, "yaml", None)
    result = code_evidence.check(root, agent="codex", cwd=str(project), event_id=event["event_id"])
    assert result["claim"] == "unknown"


def test_pre_edit_repeats_when_claim_changes_inside_already_dirty_file(history):
    root, project, _ = history
    repository(project)
    path = track(project, "package.json", '{"version":"1"}')
    capture(history, "package.json", kind="decision", selector="json:/version")

    def hint():
        return code_evidence.before_edit(root, agent="codex", session="worker", cwd=str(project), paths=["package.json"])

    path.write_text('{"version":"1", "other":true}')
    assert "verified" in hint()
    assert not hint()
    path.write_text('{"version":"2"}')
    assert "contradicted" in hint()
