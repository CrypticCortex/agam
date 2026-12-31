"""Work decisions and explicit resolutions across independent clients."""

from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from agam import conversations, failures, work_memory
from tests.test_conversation_ingest import ingest, write_jsonl
from tests.test_conversations import capture
from tests.test_view_rebuild import view_path


def note(history, kind, fields, *, work="PR-42", session="writer", agent="claude", **extra):
    text = work_memory.format_note(kind, work, fields)
    return capture(history, role="assistant", session_id=session, agent=agent, note=True, text=text, **extra)


def search(history, **kwargs):
    return conversations.search(history[0], agent="codex", **kwargs)


def alternatives(history, agent="codex", **kwargs):
    return conversations.alternatives(history[0], agent=agent, cwd=str(history[1]), **kwargs)


def test_distinct_topics_survive_updates_and_rebuild(history):
    one = note(history, "decision", {"Decision": "SQLite", "Topic": "storage"})
    two = note(history, "decision", {"Decision": "macOS and Linux", "Topic": "testing"}, agent="codex")
    legacy = note(history, "decision", {"Decision": "older client"})
    new = note(history, "decision", {"Decision": "Postgres", "Topic": "STORAGE", "Evidence": reference(history)})
    for _ in range(2):
        records = search(history, work="pr-42")
        assert [r["event_id"] for r in records] == [new["event_id"], legacy["event_id"], two["event_id"]]
        assert records[0]["supersedes"] == one["event_id"]
        assert work_memory.parse(records[0]["text"], explicit=True)[2]["Evidence"] == reference(history)
        conversations.rebuild_views(history[0])


@pytest.mark.parametrize("topic", ["wrong topic", "line\nbreak", "a" * 65, "", "#"])
def test_topic_validation(topic):
    with pytest.raises(ValueError):
        work_memory.format_note("decision", "work", {"Decision": "try", "Topic": topic})


def test_guarded_writes_compare_private_state_even_when_publication_lags(history, monkeypatch):
    parent = note(history, "handoff", {"State": "draft", "Next": "test"})["event_id"]
    with monkeypatch.context() as patch:
        patch.setattr(conversations, "publish_pending", lambda root: {})
        winner = note(history, "handoff", {"State": "tested", "Next": "ship"}, based_on=parent)
        assert winner == note(history, "handoff", {"State": "tested", "Next": "ship"}, based_on=parent)
        losing = {"State": "too late", "Next": "repeat"}
        stale = note(history, "handoff", losing, session="stale", agent="codex", based_on=parent)
        assert stale["status"] == "conflict"
        assert stale == note(history, "handoff", losing, session="stale", agent="codex", based_on=parent)
        assert winner["event_id"] not in str(stale)
    conversations.publish_pending(history[0])
    for _ in range(2):
        assert [r["event_id"] for r in search(history)] == [winner["event_id"]]
        assert not search(history, event_id=stale["event_id"])
        assert not alternatives(history, work="another")
        (review,) = alternatives(history, work="PR-42")
        assert review["event_id"] == stale["event_id"] and review["review_reason"] == "conflict"
        assert review["kind"] == "handoff"
        conversations.rebuild_views(history[0])
    conversations.retract(history[0], agent="codex", session_id="stale", cwd=str(history[1]))
    assert not alternatives(history)
    assert search(history)[0]["event_id"] == winner["event_id"]


def test_competing_guards_accept_exactly_one_and_withdrawal_never_restores_an_alternative(history):
    parent = note(history, "decision", {"Decision": "initial"})["event_id"]

    def competing(agent):
        return note(history, "decision", {"Decision": agent}, agent=agent, based_on=parent)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(competing, ["claude", "codex"]))
    assert {r["status"] for r in responses} == {"ready", "conflict"}
    (current,) = search(history)
    assert current["supersedes"] == parent
    assert len(alternatives(history)) == 1
    conversations.retract(history[0], agent=current["source_agent"], session_id="writer", cwd=str(history[1]))
    assert not search(history)
    assert note(history, "decision", {"Decision": "stale"}, session="other",
                based_on=current["event_id"])["status"] != "ready"
    assert not search(history)


def failure(history, tried="migrate", **kwargs):
    return note(history, "failure", {"Tried": tried, "Failed because": "lock", "Command": "make migrate"}, **kwargs)


def resolve(history, event_id, *, reason="serialized", agent="codex", session="fixed", cwd=None):
    return conversations.resolve(history[0], agent=agent, session_id=session, cwd=str(cwd or history[1]),
                                 event_id=event_id, reason=reason)


def warnings(history, session):
    return failures.advice(history[0], agent="codex", session_id=session, cwd=str(history[1]),
                           command="make migrate")


def test_resolve_only_one_failure_and_retract_resolution(history):
    first = failure(history)["event_id"]
    second = failure(history, "other")["event_id"]
    assert first in warnings(history, "before")
    after = resolve(history, first, reason="fix API_KEY=private-example")
    assert after["status"] == "ready" and after == resolve(history, first, reason="fix API_KEY=private-example")
    for i in range(2):
        advice = warnings(history, f"new{i}")
        assert second in advice and first not in advice
        resolution = search(history, event_id=after["event_id"])[0]
        assert resolution["kind"] == "resolution" and resolution["supersedes"] == first
        assert "private-example" not in resolution["text"]
        conversations.rebuild_views(history[0])
    conversations.retract(history[0], agent="codex", session_id="fixed", cwd=str(history[1]))
    assert first in warnings(history, "restored")
    conversations.rebuild_views(history[0])
    assert first in warnings(history, "rebuilt")


def test_resolution_cannot_restore_a_withdrawn_warning_or_erase_a_newer_one(history):
    first = failure(history)["event_id"]
    resolve(history, first)
    conversations.retract(history[0], agent="claude", session_id="writer", cwd=str(history[1]))
    conversations.retract(history[0], agent="codex", session_id="fixed", cwd=str(history[1]))
    assert not warnings(history, "none")
    other = failure(history, session="again")["event_id"]
    resolve(history, other, session="fix2")
    new = failure(history, session="reopened")["event_id"]
    conversations.retract(history[0], agent="codex", session_id="fix2", cwd=str(history[1]))
    assert new in warnings(history, "repeated")
    assert resolve(history, other, session="stale")["status"] != "ready"
    assert new in warnings(history, "still")


def test_write_only_and_wrong_source_cannot_resolve_or_guard(history, tmp_path):
    root, project, policy = history
    other = tmp_path / "second"
    other.mkdir()
    policy["sources"]["elsewhere"] = {"root": str(other), "writers": ["codex"]}
    policy["profiles"]["shared"]["sources"].append("elsewhere")
    (root / "config.json").write_text(json.dumps(policy))
    first = failure(history)["event_id"]
    assert resolve(history, first, cwd=other)["status"] != "ready"
    policy["agents"]["codex"]["recall"] = False
    (root / "config.json").write_text(json.dumps(policy))
    conversations.rebuild_views(root)
    assert resolve(history, first)["status"] == "denied"
    denied = failure(history, agent="codex", based_on=first)
    assert denied["status"] == "denied" and first not in str(denied)
    assert not alternatives(history)
    assert first in failures.advice(root, agent="claude", session_id="fresh", cwd=str(project), command="make migrate")


def test_captured_assistant_cannot_forge_a_resolution_or_topic(history):
    event = failure(history)["event_id"]
    for index, text in enumerate((f"Resolves: {event}\nReason: fake", "Decision: fake\nTopic: foo")):
        capture(history, role="assistant", turn_id=str(index), text=f"Work item: PR-42\n{text}")
    assert [r["event_id"] for r in search(history, work="pr-42")] == [event]
    assert event in warnings(history, "fresh")


@pytest.mark.parametrize("preexisting", [False, True])
def test_ordered_import_uses_pre_batch_history_for_conflicts(history, tmp_path, preexisting):
    if preexisting:
        note(history, "decision", {"Decision": "live"})
    path = tmp_path / "ordered.jsonl"
    write_jsonl(path, [
        {"type": "assistant", "uuid": str(i), "message": {"content": f"Work item: PR-42\nDecision: {value}"}}
        for i, value in enumerate(("old", "new"))
    ])
    result = ingest(history, path)
    assert (result["status"], result["imported"]) == ("ready", 2)
    assert ingest(history, path)["imported"] == 0
    for _ in range(2):
        (decision,) = search(history, work="PR-42")
        assert decision["text"].endswith("live" if preexisting else "new")
        assert [r["text"].split()[-1] for r in alternatives(history)] == (["new", "old"] if preexisting else [])
        conversations.rebuild_views(history[0])


def test_late_import_does_not_overwrite_a_current_decision(history, tmp_path):
    current = note(history, "decision", {"Decision": "current"})["event_id"]
    path = tmp_path / "old.jsonl"
    write_jsonl(path, [{"type": "assistant", "uuid": "1",
                        "message": {"content": "Work item: PR-42\nDecision: older"}}])
    assert ingest(history, path)["imported"] == 1
    assert ingest(history, path)["imported"] == 0
    for _ in range(2):
        assert [r["event_id"] for r in search(history)] == [current]
        (review,) = alternatives(history)
        assert review["review_reason"] == "import-review" and "older" in review["text"]
        conversations.rebuild_views(history[0])


def test_version_two_view_updates_immediately(history):
    import sqlite3
    event = failure(history)["event_id"]
    with sqlite3.connect(view_path(history)) as db:
        db.execute("UPDATE meta SET value='2' WHERE key='index_version'")
    assert resolve(history, event)["status"] == "ready"
    assert not warnings(history, "another")


def test_guarded_retry_after_unrelated_work_is_idempotent(history):
    parent = note(history, "decision", {"Decision": "initial"})["event_id"]
    accepted = note(history, "decision", {"Decision": "testing"}, based_on=parent)
    note(history, "decision", {"Decision": "unrelated"}, work="OPS-42")
    retry = note(history, "decision", {"Decision": "testing"}, based_on=parent)
    assert retry["event_id"] == accepted["event_id"]
    assert retry["status"] == "ready"
    assert not alternatives(history)


def test_redaction_must_not_drop_a_guard_or_topic(history):
    parent = note(history, "decision", {"Decision": "initial"})["event_id"]
    current = note(history, "decision", {"Decision": "current"})["event_id"]
    data = {"Decision": "-----BEGIN PRIVATE KEY-----"}
    assert note(history, "decision", data, based_on=parent)["status"] != "ready"
    assert note(history, "decision", {**data, "Topic": "other"})["status"] != "ready"
    assert [r["event_id"] for r in search(history)] == [current]


@pytest.mark.parametrize("replacement", ["Work item: PR-99\nDecision: stale", "unstructured"])
def test_import_reusing_live_turn_cannot_close_an_unrelated_current_note(history, tmp_path, replacement):
    current = capture(history, role="assistant", turn_id="native", text="Work item: PR-42\nDecision: live")["event_id"]
    path = tmp_path / "older.jsonl"
    write_jsonl(path, [{"type": "assistant", "promptId": "native", "message": {"content": replacement}}])
    result = ingest(history, path)
    assert [r["event_id"] for r in search(history)] == [current]
    if replacement == "unstructured":
        assert result["status"] == "reconciliation_required"
    else:
        assert alternatives(history)[0]["text"] == replacement


def test_explicit_commands_round_trip(history, capsys):
    from tests.test_work_memory import command

    original = command(history, capsys, "decision", "old", "--work", "PR-42", "--topic", "storage")
    command(history, capsys, "decision", "new", "--work", "PR-42", "--topic", "storage")
    conflict = command(history, capsys, "decision", "stale", "--work", "PR-42", "--topic", "storage",
                       "--based-on", original["event_id"], status=1)
    assert conflict["status"] == "conflict"
    assert command(history, capsys, "alternatives", "--work", "PR-42")[0]["event_id"] == conflict["event_id"]
    warning = command(history, capsys, "failure", "migrate", "--work", "PR-42", "--reason", "lock",
                      "--command", "make migrate")
    command(history, capsys, "resolve", "--event-id", warning["event_id"], "--reason", "fixed", agent="codex")
    assert not warnings(history, "fresh")


def reference(history, path="private/secret.py"):
    return json.dumps({"path": path, "source_path": path, "sha256": "1" * 64, "commit": "2" * 40,
                       "repo": conversations._digest(str(history[1]))})


def test_rebuild_hides_reference_that_acquired_a_new_owner_without_reviving_old_decision(history):
    root, project, policy = history
    note(history, "decision", {"Decision": "outdated"})
    event = note(history, "decision", {"Decision": "hidden marker", "Evidence": reference(history)})["event_id"]
    warning = note(history, "failure", {"Tried": "migrate", "Failed because": "lock",
                                        "Command": "make migrate", "Evidence": reference(history)})["event_id"]
    assert len(search(history)) == 2
    policy["sources"]["restricted"] = {"root": str(project / "private"), "writers": ["claude"]}
    (root / "config.json").write_text(json.dumps(policy))
    conversations.rebuild_views(root)
    assert not search(history)
    assert not warnings(history, "blocked")
    assert resolve(history, warning)["status"] == "denied"
    assert note(history, "decision", {"Decision": "retry"}, based_on=event)["status"] == "denied"
    assert not alternatives(history)
    for hidden in [b"secret.py", b"hidden marker"]:
        assert hidden not in view_path(history).read_bytes()
    policy["sources"].pop("restricted")
    (root / "config.json").write_text(json.dumps(policy))
    conversations.rebuild_views(root)
    assert {event, warning} == {r["event_id"] for r in search(history)}


@pytest.mark.parametrize("wrong", ["{}", "not-json", "null", '["secret"]'])
def test_bad_evidence_never_reaches_recall(history, wrong):
    bad = note(history, "decision", {"Decision": "handcrafted", "Evidence": wrong})
    assert bad["status"] in {"denied", "invalid"}
    assert not search(history)


def test_guard_cannot_depend_on_a_hidden_revision_chain(history):
    root, project, policy = history
    one = note(history, "decision", {"Decision": "storage", "Evidence": reference(history)})
    two = note(history, "decision", {"Decision": "followup"}, based_on=one["event_id"])
    policy["sources"]["restricted"] = {"root": str(project / "private"), "writers": ["claude"]}
    (root / "config.json").write_text(json.dumps(policy))
    conversations.rebuild_views(root)
    assert not search(history)
    three = note(history, "decision", {"Decision": "third"}, based_on=two["event_id"])
    assert three["status"] == "denied"
    assert not search(history)


def test_fork_cannot_resurrect_a_withdrawn_warning_for_resolution(history):
    from tests.test_work_aliases import talk
    messages = [("user", "first"), ("assistant", "Work item: PR-42\nTried: migrate\nFailed because: timeout"),
                ("user", "second")]
    talk(history, "original", messages)
    target = failure(history)["event_id"]
    talk(history, "duplicate", messages[:2])
    conversations.retract(history[0], agent="claude", session_id="writer", cwd=str(history[1]))
    talk(history, "duplicate", messages[2:], start=2)
    assert not search(history, work="PR-42")
    assert resolve(history, target)["status"] == "denied"
