import json
import shlex
import sqlite3
import subprocess

import pytest

from tests.test_conversations import history, capture
from tests.test_conversation_ingest import write_jsonl, ingest


def test_ingest_checkpoint_failure_rolls_back_messages_for_clean_retry(history, tmp_path, monkeypatch):
    from agam import conversations
    path = tmp_path / "crash.jsonl"
    write_jsonl(path, [dict(type="user", uuid="u", message={"content": "An unfinished task."})])
    set_meta = conversations._set_meta
    def crash(*args):
        raise sqlite3.OperationalError("synthetic checkpoint failure")
    monkeypatch.setattr(conversations, "_set_meta", crash)
    with pytest.raises(sqlite3.OperationalError):
        ingest(history, path)
    with sqlite3.connect(history[0] / "private" / "evidence.sqlite") as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    monkeypatch.setattr(conversations, "_set_meta", set_meta)
    assert ingest(history, path)["imported"] == 1


def test_revoked_policy_blocks_future_reads_and_cannot_republish_stale_view(history):
    from agam import conversations
    capture(history)
    root, _, config = history
    config["profiles"]["shared"]["readers"] = ["claude"]
    (root / "config.json").write_text(json.dumps(config))
    assert conversations.search(root, agent="codex") == []
    with pytest.raises(ValueError, match="policy_changed"):
        conversations.publish_pending(root)
    assert conversations.search(root, agent="codex") == []


@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_installed_isolated_hook_loads_vendored_code_in_fresh_process(history, tmp_path, agent):
    from agam.continuity_install import wire
    capture(history, text="Agam rejected opaque retries.")
    home = tmp_path / "home"
    wire(home=home, agent=agent, history_root=history[0])
    folder = home / ("." + agent)
    config = json.loads((folder / ("settings.json" if agent == "claude" else "hooks.json")).read_text())
    event = "sessionStart" if agent == "cursor" else "SessionStart"
    entry = config["hooks"][event][0]
    command = entry["command"] if agent == "cursor" else entry["hooks"][0]["command"]
    payload = {"hook_event_name": event, "session_id": "fresh", "conversation_id": "fresh", "cwd": str(history[1])}
    process = subprocess.run(shlex.split(command), input=json.dumps(payload), text=True, capture_output=True)
    assert process.returncode == 0, process.stderr
    assert "opaque retries" in process.stdout
