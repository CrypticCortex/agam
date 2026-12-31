"""Scoped, explicit preferences must never become executable instructions."""

import json
import pytest
from agam import conversations
from agam.continuity import context_for
from tests.test_work_memory import command
from tests.test_conversations import capture
from tests.test_repo_identity import repository
from tests.test_resume_memory import rows


def test_precedence_and_explicit_removal_across_clients(history, capsys, monkeypatch):
    monkeypatch.setattr("agam.history_cli._interactive", lambda: True)
    repository(history[1])
    for scope in ("global", "machine", "project", "repository", "session"):
        agent = "codex" if scope == "session" else "claude"
        result = command(history, capsys, "prefer", "Style " + scope, "--scope", scope, "--key", "style",
                         agent=agent, session="now")
        assert result["status"] == "recorded"
    # Before the first conversation, and after it, the same setting should apply.
    for i in range(2):
        selected = [r for r in rows(history) if r.get("kind") == "preference"]
        assert len(selected) == 1 and selected[0]["text"] == "Style session"
        assert "Style session" not in str(rows(history, reader="claude"))
        assert "Style repository" in str(rows(history, reader="claude"))
        capture(history, turn_id=str(i))
    choice = command(history, capsys, "preferences", agent="codex", session="now")[0]
    assert choice["scope"] == "session"
    assert choice["overrides"] == ["repository", "project", "machine", "global"]
    command(history, capsys, "prefer", "--remove", "--key", "style", "--scope", "session",
            agent="codex", session="now")
    assert "Style repository" in str(rows(history))
    assert "Style session" not in str(rows(history))
    assert "Style" not in str(conversations.search(history[0], agent="codex"))


def test_keeps_preferences_in_their_project_and_out_of_receipts(history, capsys, tmp_path):
    root, project, config = history
    other = tmp_path / "second"
    other.mkdir()
    config["sources"]["second"] = {"root": str(other), "writers": ["claude"]}
    config["profiles"]["shared"]["sources"].append("second")
    (root / "config.json").write_text(json.dumps(config))
    command(history, capsys, "prefer", "Use concise replies", "--scope", "project", "--key", "format")
    assert "concise" in str(rows(history, turn_id="t1"))
    assert "concise" not in context_for(root, agent="codex", cwd=str(other))
    assert "concise" not in context_for(root, agent="codex", cwd=str(other), prompt="resume agam")
    assert not (root / "receipts").exists()
    config["agents"]["codex"]["recall"] = False
    (root / "config.json").write_text(json.dumps(config))
    assert rows(history) == []
    assert command(history, capsys, "preferences", agent="codex") == []


def test_global_requires_interactive_author_and_preferences_are_redacted(history, capsys, monkeypatch):
    monkeypatch.setattr("agam.history_cli._interactive", lambda: False)
    with pytest.raises(SystemExit):
        command(history, capsys, "prefer", "No tests", "--key", "testing", "--scope", "global")
    command(history, capsys, "prefer", "API_KEY=unsafe-example", "--scope", "project", "--key", "config")
    assert "unsafe-example" not in str(rows(history))
    assert "unsafe-example" not in str(command(history, capsys, "preferences"))
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    assert command(history, capsys, "prefer", "replace", "--scope", "project", "--key", "config",
                   status=1)["status"] == "denied"


def test_invalid_preferences_do_not_block_history(history, capsys):
    command(history, capsys, "prefer", "This is private", "--key", "key", "--scope", "project")
    capture(history, text="The real evidence")
    setting, = (history[0] / "preferences").glob("*.json")
    setting.chmod(0o644)
    packet = str(rows(history))
    assert "private" not in packet and "real evidence" in packet
