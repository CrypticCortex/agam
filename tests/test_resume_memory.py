"""Cross-client memory backed by currently visible evidence."""

import json
import pytest
from agam import conversations
from agam.continuity import context_for
from tests.test_conversations import capture
from tests.test_work_memory import command


def rows(history, prompt="Resume PR-42", reader="codex", **kwargs):
    message = context_for(history[0], agent=reader, cwd=str(history[1]), session_id="now",
                          prompt=prompt, limit_bytes=6144, **kwargs)
    assert len(message.encode()) <= 6144
    return [json.loads(line) for line in message.splitlines()[1:]]


@pytest.mark.parametrize("writer,reader", [("claude", "codex"), ("codex", "claude")])
def test_answer_follows_the_question_in_the_same_conversation(history, capsys, writer, reader):
    question = command(history, capsys, "handoff", "--work", "PR-42", "--state", "built", "--next", "ship",
                       "--open", "Which launch date?", agent=writer, session="work")["event_id"]
    capture(history, agent=writer, session_id="unrelated", text="Monday.")
    reply = capture(history, agent=writer, session_id="work", text="Friday.")["event_id"]
    for i in range(9):
        capture(history, agent=writer, turn_id=str(i), text="Which font should I use?")
    for prompt in ("Resume PR-42", "Continue"):
        packet = rows(history, prompt, reader)
        related = [r for r in packet if r.get("possible_answer_to") == question]
        assert [r["event_id"] for r in related] == [reply]
        assert related[0]["answer_match"] == "reply"
    conversations.retract(history[0], agent=writer, session_id="work", cwd=str(history[1]))
    assert reply not in str(rows(history, reader=reader))


@pytest.mark.parametrize("reply", ["PR-99 launches Friday", "Which date?", "Fix the sidebar.", "Got it."])
def test_an_adjacent_message_alone_is_not_an_answer(history, capsys, reply):
    command(history, capsys, "handoff", "--work", "PR-42", "--state", "built", "--next", "ship",
            "--open", "Which launch date?", session="same")
    capture(history, session_id="same", text=reply)
    assert not any(r.get("possible_answer_to") for r in rows(history))


def test_timeline_only_exposes_authorized_work_revisions(history, capsys):
    def decision(text, session, work="PR-42"):
        return command(history, capsys, "decision", text, "--topic", "storage", "--work", work,
                       session=session)["event_id"]
    old = decision("Use SQLite", "old")
    decision("other work", "another", "PR-99")
    new = decision("Use Postgres", "new")

    def timeline(*args):
        return command(history, capsys, "timeline", "--work", "pr-42", *args, agent="codex")

    assert [(r["event_id"], r["current"]) for r in timeline()] == [(old, False), (new, True)]
    assert timeline("--limit", "1")[0]["event_id"] == new
    assert old not in str([r["event_id"] for r in command(history, capsys, "search", "--work", "PR-42")])
    conversations.retract(history[0], agent="claude", session_id="old", cwd=str(history[1]))
    assert old not in json.dumps(timeline())
    assert len(timeline()) == 1
    history[2]["agents"]["codex"]["recall"] = False
    (history[0] / "config.json").write_text(json.dumps(history[2]))
    assert timeline() == []


@pytest.mark.parametrize("prompt, intent, kind", [
    ("Why was PR-42 built this way?", "rationale", "decision"),
    ("Fix the database error PR-42", "debug", "failure"),
    ("What's left on PR-42?", "pending", "handoff"),
    ("Refactor PR-42", "change", "decision"),
])
def test_intent_prioritizes_evidence_under_pressure(history, capsys, prompt, intent, kind):
    command(history, capsys, "handoff", "--work", "PR-42", "--state", "built", "--next", "ship")
    command(history, capsys, "decision", "Use WAL", "--work", "PR-42")
    command(history, capsys, "failure", "database error", "--work", "PR-42", "--reason", "locked")
    for i in range(3):
        capture(history, turn_id=str(i), role="assistant", text="irrelevant " * 210)
    explain = {}
    packet = rows(history, prompt, explain=explain)
    assert explain["intent"] == intent
    assert next(r for r in packet if r.get("kind") and "text" in r)["kind"] == kind


def test_installed_reader_detects_different_handoff_checkout(history, capsys, tmp_path):
    import subprocess
    import sys
    from agam.continuity_install import wire
    from tests.test_repo_identity import git, repository

    root, main, _ = history
    repository(main)
    other = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(other))
    release_file = main / "src/app.py"
    release_file.write_text("def released(): pass\n")
    handoff = command(history, capsys, "handoff", "--work", "PR-42", "--state", "built", "--next", "ship",
                      "--path", "src/app.py", "--selector", "python:released", "--test-result", "passed")
    home = tmp_path / "agent"
    wire(home=home, agent="codex", history_root=root)

    def resume():
        script = home / ".codex/hooks/agam-continuity/conversation_capture.py"
        payload = dict(hook_event_name="UserPromptSubmit", cwd=str(other), prompt="Continue",
                       session_id="resume", turn_id="1")
        result = subprocess.run([sys.executable, "-I", "-S", str(script), "--agent", "codex",
                                 "--history-root", str(root)], input=json.dumps(payload), capture_output=True,
                                text=True, cwd=other, check=True)
        packet = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert handoff["event_id"] in packet and "sha256" not in packet
        return json.loads(packet.splitlines()[1])["verification"]

    mismatch = resume()
    assert mismatch["claim"] == "contradicted" and mismatch["test_result"] == "unknown"
    (other / "src/app.py").write_bytes(release_file.read_bytes())
    matched = resume()
    assert matched["claim"] == "verified" and matched["test_result"] == "passed"
    assert matched["test_source"] == "reported"


@pytest.mark.parametrize("change", ["withdraw", "revise"])
def test_confirmed_quotation_follows_its_evidence_after_promotion(history, capsys, change):
    capture(history, text="Correction: PR-42 deploys in Dublin.")
    suggestion, = command(history, capsys, "suggest", agent="codex")
    command(history, capsys, "promote", "--candidate-id", suggestion["candidate_id"], "--confirm",
            session="review", agent="codex")
    assert "Dublin" in str(rows(history))
    if change == "withdraw":
        conversations.retract(history[0], agent="claude", session_id="old-chat", cwd=str(history[1]))
    else:
        capture(history, text="Correction: PR-42 deploys in Berlin.")
    for _ in range(2):
        assert "Dublin" not in str(rows(history))
        assert not command(history, capsys, "timeline", "--work", "PR-42", agent="codex")
        conversations.rebuild_views(history[0])


def test_verified_context_and_preferences_can_coexist(history, capsys):
    from tests.test_repo_identity import repository
    repository(history[1])
    command(history, capsys, "prefer", "Be concise", "--key", "style", "--scope", "project")
    command(history, capsys, "decision", "Use SQLite", "--work", "PR-42", "--path", "src/app.py")
    explain = {}
    packet = rows(history, explain=explain)
    assert {r["kind"] for r in packet} == {"decision", "preference"}
    assert any(r.get("verification", {}).get("state") == "unchanged" for r in packet)
    assert any(r.get("preference") == "style" for r in explain["items"])


def test_resume_joins_objective_drift_decisions_and_pending_work(history, capsys):
    from agam import activity
    from tests.test_repo_identity import repository
    root, project, _ = history
    repository(project)
    activity.record_edits(root, agent="claude", session_id="writer-1", cwd=str(project), paths=["src/app.py"])
    command(history, capsys, "decision", "Keep WAL", "--work", "PR-42")
    command(history, capsys, "failure", "Bulk load", "--reason", "Lock", "--work", "PR-42")
    command(history, capsys, "handoff", "--work", "PR-42", "--objective", "Port storage", "--state", "Ready",
            "--next", "Ship", "--open", "When?", "--recent-edits", "--test-result", "passed")
    (project / "src/app.py").write_text("x = 42\n")
    result = command(history, capsys, "resume", agent="codex")
    assert result["work"] == "pr-42"
    assert result["handoff"]["objective"] == "Port storage" and result["handoff"]["next"] == "Ship"
    assert result["handoff"]["verification"]["test_result"] == "unknown"
    assert result["decisions"][0]["decision"] == "Keep WAL"
    assert result["failures"][0]["tried"] == "Bulk load"
    assert not (root / "receipts").exists()
    command(history, capsys, "handoff", "--work", "PR-99", "--state", "Wait", "--next", "Review")
    choice = command(history, capsys, "resume", agent="codex")
    assert choice == {"status": "choose_work", "items": ["pr-99", "pr-42"]}
    assert "Lock" not in json.dumps(command(history, capsys, "resume", "--work", "PR-99", agent="codex"))


def test_recent_edits_do_not_snapshot_another_session(history, capsys):
    from agam import activity
    from tests.test_repo_identity import repository
    root, project, _ = history
    repository(project)
    activity.record_edits(root, agent="claude", session_id="different", cwd=str(project), paths=["src/app.py"])
    with pytest.raises(SystemExit):
        command(history, capsys, "handoff", "--work", "PR-42", "--state", "a", "--next", "b", "--recent-edits")
    assert not conversations.search(root, agent="codex")


def test_advice_uses_receiving_worktree_for_reported_failure(history, tmp_path, capsys):
    from agam.hooks.conversation_capture import handle
    from tests.test_repo_identity import git, repository

    root, main, _ = history
    repository(main)
    other = tmp_path / "second_checkout"
    git(main, "worktree", "add", "-q", str(other))
    command(history, capsys, "failure", "migration", "--reason", "timeout", "--work", "PR-42",
            "--command", "make migrate", "--path", "src/app.py", "--selector", "python:x", "--test-result", "failed")
    (other / "src/app.py").write_text("z = 2\n")
    payload = dict(hook_event_name="PreToolUse", cwd=str(other), session_id="watch",
                   tool_name="Bash", tool_input={"command": "rtk make migrate"})
    result = handle(payload, agent="codex", root=root)["hookSpecificOutput"]["additionalContext"]
    assert "sha256" not in result
    check = json.loads(result.splitlines()[1])["verification"]
    assert check["claim"] == "contradicted" and check["test_result"] == "unknown"
