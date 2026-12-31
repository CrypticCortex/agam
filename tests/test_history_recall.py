"""Exercise history as another reader, including previews and the installed packet budget."""

import json

import pytest

from agam import conversations
from agam.continuity import context_for
from tests.test_conversations import capture
from tests.test_work_memory import command


def handoff(history, capsys):
    return command(history, capsys, "handoff", "--work", "PR-42", "--state", "parser built",
                   "--next", "ship it", "--open", "Which launch date?")["event_id"]


def packet(history, **options):
    result = context_for(history[0], agent="codex", cwd=str(history[1]), prompt="Resume PR-42",
                         session_id="reader", limit_bytes=6144, **options)
    assert len(result.encode()) <= 6144
    return [json.loads(line) for line in result.splitlines()[1:]]


def test_answer_filter_precedes_limit_and_preserves_aliases(history, capsys, monkeypatch):
    asked = handoff(history, capsys)
    monkeypatch.setattr("agam.history_cli._interactive", lambda: True)
    command(history, capsys, "alias", "--work", "PR-41", "--to", "PR-42")
    good = command(history, capsys, "decision", "Launch date is Friday", "--work", "PR-41")
    other = capture(history, text="The launch date might be Saturday.")
    for i in range(5):
        command(history, capsys, "decision", "Which launch date? Sunday", "--work", f"PR-{90+i}")
    answers = {row["event_id"]: row for row in packet(history) if row.get("possible_answer_to") == asked}
    assert set(answers) == {good["event_id"], other["event_id"]}
    assert answers[good["event_id"]]["via_alias"]
    assert answers[other["event_id"]]["answer_match"] == "text"


@pytest.mark.parametrize("length", [2300, 2500, 2600, 4800, 5000, 5400])
def test_named_handoff_survives_pressure_without_losing_recent_corrections(history, capsys, length):
    asked = handoff(history, capsys)
    capture(history, turn_id="earlier", text="The launch date is Friday")
    for role in ("user", "assistant"):
        capture(history, role=role, text=(f"{role} correction. " + "still blocked " * 400)[:length])
    rows = packet(history)
    assert any(r["event_id"] == asked for r in rows)
    assert any("assistant correction" in r.get("text", "") for r in rows)
    if length <= 2600:
        assert any("user correction" in r.get("text", "") for r in rows)


def test_explain_describes_the_hook_without_receipts(history, capsys):
    asked = handoff(history, capsys)
    capture(history, text="Friday " * 1500)
    report = command(history, capsys, "context", "Resume PR-42", "--turn", "t1", "--explain",
                     session="reader", agent="codex")
    assert not (history[0] / "receipts").exists()
    assert report["budget_bytes"] == 6144 and report["bytes"] <= 6144
    assert any(r["event_id"] == asked and "handoff" in r["reasons"] for r in report["items"])
    assert any(r["delivery"] == "pointer" for r in report["items"])
    assert "Friday" not in json.dumps(report)
    assert report["bytes"] == len(context_for(history[0], agent="codex", cwd=str(history[1]),
                                             prompt="Resume PR-42", session_id="reader", limit_bytes=6144).encode())
    policy = history[2]
    policy["profiles"]["shared"]["readers"].remove("codex")
    (history[0] / "config.json").write_text(json.dumps(policy))
    assert command(history, capsys, "context", "--explain", agent="codex") == {}


def test_window_obeys_current_visibility_writer_and_session(history, capsys):
    for i in range(5):
        event = capture(history, turn_id=str(i), text=str(i))
        if i == 2:
            anchor = event["event_id"]
        capture(history, session_id="not-this-session", text="other")
        capture(history, agent="cursor", text="other agent")

    def window():
        return command(history, capsys, "search", "--event-id", anchor, "--around", "1", agent="codex")

    assert [r["text"] for r in window()] == ["1", "2", "3"]
    conversations.retract(history[0], agent="claude", session_id="old-chat", cwd=str(history[1]))
    assert window() == []


def test_feedback_does_not_turn_negative_ratings_into_approval(history, capsys):
    eid = capture(history)["event_id"]
    packet(history, turn_id="turn")
    opts = dict(agent="codex", session="reader")
    command(history, capsys, "feedback", "outdated", "--event-id", eid, "--reason", "API_KEY=secret-value", **opts)
    command(history, capsys, "outcome", "failed", "--event-id", eid, **opts)
    from agam import recall_receipts
    recall_receipts.record_citations(history[0], agent="codex", session_id="reader", text=eid)
    summary = command(history, capsys, "metrics", **opts)
    assert summary["cited"] == summary["outdated"] == summary["failed"] == 1
    assert summary["helpful"] == summary["unrated"] == 0
    assert summary["events"][0]["outdated"] == 1
    assert "secret-value" not in json.dumps(summary)
    assert b"secret-value" not in (history[0] / "receipts/codex.sqlite").read_bytes()


def test_legacy_ratings_remain_ambiguous_on_upgrade(history):
    import sqlite3
    from agam import recall_receipts
    root, project, policy = history
    eid = capture(history)["event_id"]
    path = root / "receipts/codex.sqlite"
    path.parent.mkdir()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE receipts(scope,session,turn,event,outcome,UNIQUE(scope,session,turn,event))")
        scope = recall_receipts._scope(policy, "codex", "agam")
        db.execute("INSERT INTO receipts VALUES(?,?,?,?,?)", (scope, "s", "t", eid, "used"))
    packet(history, turn_id="another")
    report = recall_receipts.metrics(root, agent="codex", cwd=str(project))
    assert report["legacy"] == report["unrated"] == 1
    assert report["cited"] == report["helpful"] == 0
    assert report["injected"] == 2


def test_window_hides_a_more_recent_revision_of_the_anchor(history, capsys):
    original = capture(history, text="draft")
    capture(history, text="new")
    assert command(history, capsys, "search", "--event-id", original["event_id"],
                   "--around", "2", agent="codex") == []


def test_explicit_search_can_require_all_terms(history, capsys):
    capture(history, text="rerun the staging migration")
    capture(history, turn_id="next", text="staging only")
    assert len(command(history, capsys, "search", "staging migration", agent="codex")) == 2
    rows = command(history, capsys, "search", "staging migration", "--match", "all", agent="codex")
    assert [r["text"] for r in rows] == ["rerun the staging migration"]


@pytest.mark.parametrize("reader", ["claude", "codex"])
def test_explicit_path_warns_on_drift_in_copied_hook_only_for_that_file(history, tmp_path, capsys, reader):
    import subprocess
    import sys
    from agam.continuity_install import wire
    from tests.test_repo_identity import repository

    root, project, _ = history
    repository(project)
    home = tmp_path / "home"
    wire(home=home, agent=reader, history_root=root)
    script = home / f".{reader}/hooks/agam-continuity/conversation_capture.py"
    writer = "claude" if reader == "codex" else "codex"
    event = command(history, capsys, "decision", "Use SQLite", "--work", "PR-42",
                    "--topic", "storage", "--path", "src/app.py", agent=writer)["event_id"]

    def before(path, session="reader"):
        tool, data = (("Edit", {"file_path": str(project / path)}) if reader == "claude" else
                      ("apply_patch", {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n-x\n+y\n*** End Patch\n"}))
        payload = dict(hook_event_name="PreToolUse", session_id=session, tool_name=tool, tool_input=data,
                       cwd=str(project), turn_id="t1", prompt_id="t1")
        result = subprocess.run([sys.executable, "-I", "-S", str(script), "--agent", reader,
                                 "--history-root", str(root)], input=json.dumps(payload), check=True, text=True,
                                cwd=tmp_path, capture_output=True)
        return json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")

    (project / "src/app.py").write_text("x = 42")
    assert before("src/app-other.py") == ""
    message = before("src/app.py")
    assert "changed" in message and event in message and "Use SQLite" in message
    assert before("src/app.py") == ""
    assert command(history, capsys, "check", "--event-id", event, agent=reader)["state"] == "changed"
    conversations.retract(root, agent=writer, session_id="writer-1", cwd=str(project))
    assert before("src/app.py", "next") == ""


def test_answer_search_does_not_mix_other_ticket_mentions_into_plain_text(history, capsys):
    asked = handoff(history, capsys)
    capture(history, text="For PR-42, the launch date is Friday.")
    for i in range(6):
        capture(history, turn_id=f"other-{i}", text=f"PR-{80+i} launch date this Sunday.")
    tagged = [r["text"] for r in packet(history) if r.get("possible_answer_to") == asked]
    assert tagged == ["For PR-42, the launch date is Friday."]


@pytest.mark.parametrize("length", [2600, 2610, 2620])
def test_large_session_id_leaves_room_for_user_correction(history, capsys, length):
    asked = command(history, capsys, "handoff", "--work", "PR-42", "--state", "a", "--next", "b",
                    "--open", "Launch date?", session="3635eddd-c291-4677-b062-c75b5b9a2f40")["event_id"]
    for role in ("user", "assistant"):
        capture(history, turn_id="t2600", role=role, text=(f"correction {role} " + "x" * 3000)[:length])
    rows = packet(history)
    assert any("correction user" in row.get("text", "") for row in rows)
    assert any(row["event_id"] == asked for row in rows)


@pytest.mark.parametrize("query", ["!", "term " * 17])
def test_match_all_rejects_queries_that_cannot_match_as_written(history, capsys, query):
    with pytest.raises(SystemExit):
        command(history, capsys, "search", query, "--match", "all", agent="codex")
