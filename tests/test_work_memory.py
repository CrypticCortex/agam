"""Exercise the CLI, installed hook, view, revocation and receipts together."""

import json
import sqlite3
import subprocess
import sys

import pytest

from agam import cli, conversations, recall_receipts
from agam.continuity import context_for
from agam.continuity_install import wire
from agam.hooks.conversation_capture import handle
from tests import test_conversations as fixtures

history, nested, capture = fixtures.history, fixtures.nested, fixtures.capture


def command(history, capsys, *args, agent="claude", session="writer-1", status=0):
    root, project, _ = history
    code = cli.main(["history", *args, "--root", str(root), "--cwd", str(project),
                     "--agent", agent, "--session", session])
    out = capsys.readouterr()
    assert code == status, out
    return json.loads(out.out)


def test_work_handoff_stays_visible_and_is_replaced_across_agents(history, capsys):
    root, project, _ = history
    first = command(history, capsys, "handoff", "--work", "PR-32", "--state", "legacy draft", "--next", "test")
    update = command(history, capsys, "handoff", "--work", "pr-32", "--state", "reviewed",
                     "--next", "verify build", "--open", "shipping date", agent="codex", session="s2")
    for i in range(12):
        capture(history, text=f"Routine update {i}", turn_id=f"routine-{i}")
    packet = context_for(root, agent="claude", session_id="new", cwd=str(project))
    assert "reviewed" in packet and "shipping date" in packet and "legacy draft" not in packet
    assert conversations.search(root, agent="cursor", query="legacy") == []
    (note,) = command(history, capsys, "search", "--work", "PR-32", agent="cursor")
    assert note["event_id"] == update["event_id"]
    assert note["supersedes"] == first["event_id"]
    assert (note["kind"], note["source_agent"], note["session_id"]) == ("handoff", "codex", "s2")
    assert context_for(root, agent="claude", cwd=str(project), work="other") == ""


def test_failure_and_decision_coexist_and_dont_persist_secrets(history, capsys):
    root, project, _ = history
    command(history, capsys, "decision", "use cobalt", "--work", "api")
    command(history, capsys, "decision", "use teal", "--work", "api")
    failure = ["failure", "build cobalt", "--reason", "API_KEY=private-example", "--work", "api"]
    one = command(history, capsys, *failure)
    assert one == command(history, capsys, *failure)
    command(history, capsys, "failure", "other test", "--reason", "timeout", "--work", "api")
    notes = conversations.search(root, agent="codex", work="api")
    assert len(notes) == 3
    assert all("use cobalt" not in n["text"] for n in notes)
    assert all(b"private-example" not in p.read_bytes() for p in root.rglob("*.sqlite"))
    for i in range(10):
        capture(history, text="more recent", turn_id=f"turn-{i}")
    packet = context_for(root, agent="codex", cwd=str(project), prompt="build cobalt")
    assert "Failed because" in packet and one["event_id"] in packet


def test_only_exact_assistant_summaries_are_indexed(history):
    body = "Work item: api\nState: ready\nNext: ask\nOpen: none"
    capture(history, text=body)
    capture(history, role="assistant", turn_id="excerpt", text=body + "\nUnrelated text")
    assert not conversations.search(history[0], agent="codex", work="api")
    event = capture(history, role="assistant", text=body)
    (record,) = conversations.search(history[0], agent="codex", work="api")
    assert record["event_id"] == event["event_id"]
    capture(history, role="assistant", text="I retract that")
    assert not conversations.search(history[0], agent="codex", work="api")


def test_withdraw_session_prevents_replay_and_keeps_evidence(history, capsys):
    root, *_ = history
    command(history, capsys, "decision", "abandoned approach", "--work", "a", session="s0")
    command(history, capsys, "decision", "incorrect solution", "--work", "a")
    command(history, capsys, "failure", "trial", "--reason", "misdiagnosed", "--work", "a")
    capture(history, agent="codex", session_id="writer-1", text="unrelated writer")
    assert command(history, capsys, "retract") == {"status": "retracted", "events": 2}
    assert command(history, capsys, "retract")["events"] == 0
    assert command(history, capsys, "decision", "replay", "--work", "a", status=1)["status"] == "withdrawn"
    assert [r["text"] for r in conversations.search(root, agent="codex")] == ["unrelated writer"]
    with sqlite3.connect(root / "private/evidence.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM events WHERE text LIKE '%incorrect solution%'").fetchone()[0] == 1


def test_nested_project_cannot_be_read_rated_or_retracted(history, nested):
    root, *_ = history
    cwd = str(nested / "private")
    capture(history, cwd=cwd, role="assistant", text="Work item: tiny\nDecision: restricted")
    assert not conversations.search(root, agent="codex", work="tiny")
    assert not context_for(root, agent="codex", cwd=cwd, session_id="x", turn_id="t")
    assert recall_receipts.metrics(root, agent="codex", cwd=cwd)["status"] == "denied"
    assert conversations.retract(root, agent="codex", cwd=cwd, session_id="old-chat")["status"] == "denied"
    assert conversations.search(root, agent="claude", work="tiny")


def test_receipts_count_complete_lines_only_and_never_save_prompts(history, capsys):
    root, project, _ = history
    small = capture(history, text="small but complete")["event_id"]
    large = capture(history, text="too big " * 3000, turn_id="big")["event_id"]
    args = dict(agent="codex", session_id="private-session", cwd=str(project), limit_bytes=1500,
                prompt="private-prompt", turn_id="private-turn")
    packet = context_for(root, **args)
    assert small in packet and large in packet and "text omitted" in packet
    assert context_for(root, **args) == packet
    assert command(history, capsys, "metrics", agent="codex")["injected"] == 1
    assert command(history, capsys, "metrics", agent="claude")["injected"] == 0
    for event, session in [(large, "private-session"), (small, "another-session")]:
        assert command(history, capsys, "feedback", "used", "--event-id", event, agent="codex",
                       session=session, status=1)["status"] == "no_receipt"
    for _ in range(2):
        command(history, capsys, "feedback", "ignored", "--event-id", small, agent="codex", session="private-session")
    summary = command(history, capsys, "metrics", agent="codex")
    assert summary["ignored"] == 1 and summary["used"] == summary["unrated"] == 0
    data = (root / "receipts/codex.sqlite").read_bytes()
    for value in (b"private-session", b"private-prompt", b"private-turn", b"small but complete"):
        assert value not in data


def test_installed_hook_resolves_local_modules_and_measures_citation(history, tmp_path):
    root, project, _ = history
    event = capture(history, role="assistant", text="Work item: pr-1\nDecision: local build")["event_id"]
    home = tmp_path / "agent"
    wire(home=home, agent="codex", history_root=root)
    script = home / ".codex/hooks/agam-continuity/conversation_capture.py"

    def run(name, **changes):
        payload = dict(hook_event_name=name, session_id="r1", turn_id="t1", cwd=str(project), **changes)
        result = subprocess.run([sys.executable, "-I", "-S", str(script), "--agent", "codex",
                                 "--history-root", str(root)], input=json.dumps(payload), text=True,
                                check=True, capture_output=True, cwd=tmp_path)
        return json.loads(result.stdout)

    assert event in run("SessionStart")["hookSpecificOutput"]["additionalContext"]
    assert run("Stop", last_assistant_message=f"Using evidence {event}") == {}
    stats = recall_receipts.metrics(root, agent="codex", cwd=str(project))
    assert stats["used"] == stats["injected"] == 1


def test_revoked_reader_gets_no_feedback_or_context(history):
    root, project, policy = history
    capture(history)
    kwargs = dict(agent="codex", session_id="s", cwd=str(project), turn_id="p")
    assert context_for(root, **kwargs)
    policy["profiles"]["shared"]["readers"].remove("codex")
    (root / "config.json").write_text(json.dumps(policy))
    assert not context_for(root, **kwargs)
    assert recall_receipts.metrics(root, agent="codex", cwd=str(project)) == {"status": "denied"}


def test_failed_receipt_storage_leaves_recall_intact(history, tmp_path):
    root, project, _ = history
    capture(history)
    (root / "receipts").symlink_to(tmp_path)
    packet = context_for(root, agent="codex", session_id="s", turn_id="p", cwd=str(project))
    assert "ordinary discussions" in packet
    assert not (tmp_path / "codex.sqlite").exists()


def test_cursor_dropped_prompt_context_has_no_receipt(history):
    root, project, _ = history
    capture(history)
    handle(dict(hook_event_name="beforeSubmitPrompt", conversation_id="cursor", generation_id="1",
                cwd=str(project), prompt="hi"), agent="cursor", root=root)
    assert not (root / "receipts/cursor.sqlite").exists()


@pytest.mark.parametrize("args", [
    ["decision", "text", "--work", "../bad"],
    ["failure", "try", "--work", "a"],
    ["handoff", "--state", "one\nNext: bad", "--next", "next", "--work", "a"],
])
def test_invalid_summaries_never_reach_storage(history, capsys, args):
    with pytest.raises(SystemExit):
        command(history, capsys, *args)
    assert not (history[0] / "private").exists()


@pytest.mark.parametrize("kind", ["decision", "handoff"])
def test_intentional_reversion_is_current_and_retries_are_idempotent(history, capsys, kind):
    def write(value):
        fields = [value] if kind == "decision" else ["--state", value, "--next", "verify"]
        return command(history, capsys, kind, *fields, "--work", "ticket")

    first = write("before")
    second = write("after")
    final = write("before")
    assert final["event_id"] != first["event_id"]
    assert write("before") == final
    (note,) = conversations.search(history[0], agent="codex", work="ticket")
    assert note["supersedes"] == second["event_id"]
    assert "before" in note["text"] and "after" not in note["text"]


def test_citation_respects_prompt_selected_project(history, tmp_path):
    root, here, policy = history
    other = tmp_path / "elsewhere"
    other.mkdir()
    policy["sources"]["elsewhere"] = {"root": str(other), "writers": ["claude"]}
    policy["profiles"]["shared"]["sources"].append("elsewhere")
    (root / "config.json").write_text(json.dumps(policy))
    eid = capture(history, cwd=str(other), text="other project")["event_id"]
    reader = dict(agent="codex", session_id="session", cwd=str(here))
    assert eid in context_for(root, prompt="review elsewhere", turn_id="t", **reader)
    assert recall_receipts.feedback(root, **reader, event_ids=[eid], outcome="ignored")["status"] == "recorded"
    assert recall_receipts.metrics(root, agent="codex", cwd=str(other))["ignored"] == 1
    recall_receipts.record_citations(root, **reader, text=f"See {eid}.")
    assert recall_receipts.metrics(root, agent="codex", cwd=str(other))["used"] == 1
    assert recall_receipts.metrics(root, agent="codex", cwd=str(here))["injected"] == 0
