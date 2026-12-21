import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_conversations import history, nested


def run_hook(history, pinned_agent, event, **fields):
    from agam.hooks.conversation_capture import handle
    payload = dict(hook_event_name=event, session_id="old-chat", conversation_id="old-chat", turn_id="turn-1", prompt_id="turn-1", generation_id="turn-1", cwd=str(history[1]))
    payload.update(fields)
    return handle(payload, agent=pinned_agent, root=history[0])


@pytest.mark.parametrize("agent,prompt_event,response_event", [("claude", "UserPromptSubmit", "Stop"), ("codex", "UserPromptSubmit", "Stop"), ("cursor", "beforeSubmitPrompt", "afterAgentResponse")])
def test_one_turn_visible_chat_reaches_next_session(history, agent, prompt_event, response_event):
    from agam import conversations
    run_hook(history, agent, prompt_event, prompt="We rejected hidden retries for Agam.")
    run_hook(history, agent, response_event, last_assistant_message="Next: make failures visible.", text="Next: make failures visible.")
    records = conversations.search(history[0], agent="codex")
    assert {record["role"] for record in records} == {"user", "assistant"}
    response = run_hook(history, agent, "sessionStart" if agent == "cursor" else "SessionStart", session_id="next-chat", conversation_id="next-chat")
    assert "hidden retries" in json.dumps(response)
    assert "make failures visible" in json.dumps(response)
    assert "block" not in response


def test_payload_cannot_override_pinned_agent(history):
    from agam import conversations
    run_hook(history, "claude", "UserPromptSubmit", agent="codex", profile="forged", prompt="visible")
    assert conversations.search(history[0], agent="codex")[0]["source_agent"] == "claude"


def test_missing_stable_id_reports_incomplete_without_text_dedup(history):
    from agam import conversations
    response = run_hook(history, "claude", "UserPromptSubmit", turn_id=None, prompt_id=None, generation_id=None, prompt="Repeat this")
    assert "stable_turn_id_missing" in json.dumps(response)
    assert conversations.search(history[0], agent="codex") == []


@pytest.mark.parametrize("event", ["SubagentStop", "afterAgentThought", "InstructionsLoaded", "PreToolUse"])
def test_internal_events_are_not_captured(history, event):
    from agam import conversations
    assert run_hook(history, "claude", event, text="hidden", last_assistant_message="hidden") == {}
    assert conversations.search(history[0], agent="codex") == []


def test_standalone_hook_new_process_sees_previous_capture(history):
    from agam.hooks import conversation_capture
    script = Path(conversation_capture.__file__)
    options = [sys.executable, str(script), "--agent", "codex", "--history-root", str(history[0])]
    payload = dict(hook_event_name="UserPromptSubmit", session_id="first", turn_id="one", cwd=str(history[1]), prompt="Agam must retain rejected approaches.")
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    first = subprocess.run(options, input=json.dumps(payload), text=True, capture_output=True, env=environment, check=True)
    assert first.stdout.strip()
    payload.update(hook_event_name="SessionStart", session_id="second")
    second = subprocess.run(options, input=json.dumps(payload), text=True, capture_output=True, env=environment, check=True)
    packet = json.loads(second.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "rejected approaches" in packet
    assert len(packet.encode("utf-8")) <= 8192


def test_disabled_policy_never_opens_payload_transcript(history, monkeypatch):
    root, _, config = history
    config["agents"]["codex"]["capture"] = False
    (root / "config.json").write_text(json.dumps(config))
    response = run_hook(history, "codex", "Stop", transcript_path="/forbidden/private-session.jsonl", last_assistant_message="not captured")
    assert response == {}
    assert not (root / "private").exists()


@pytest.mark.parametrize("agent,prompt_event,response_event", [("claude", "UserPromptSubmit", "Stop"), ("codex", "UserPromptSubmit", "Stop"), ("cursor", "beforeSubmitPrompt", "afterAgentResponse")])
def test_unrelated_directory_is_neither_warned_nor_given_history(history, tmp_path, agent, prompt_event, response_event):
    from agam import conversations
    run_hook(history, agent, prompt_event, prompt="We rejected hidden retries for Agam.")
    elsewhere = dict(cwd=str(tmp_path / "unrelated"), session_id="next-chat", conversation_id="next-chat")
    start = run_hook(history, agent, "sessionStart" if agent == "cursor" else "SessionStart", **elsewhere)
    prompt = run_hook(history, agent, prompt_event, prompt="what is the weather", **elsewhere)
    stop = run_hook(history, agent, response_event, last_assistant_message="sunny", text="sunny", **elsewhere)
    assert start == {} and stop == {}
    assert prompt == ({"continue": True} if agent == "cursor" else {})
    assert len(conversations.search(history[0], agent="codex")) == 1


def test_publication_problem_is_still_reported(history, monkeypatch):
    from agam import conversations
    def fail(root):
        raise sqlite3.OperationalError("synthetic publication failure")
    monkeypatch.setattr(conversations, "publish_pending", fail)
    response = run_hook(history, "claude", "UserPromptSubmit", prompt="visible")
    assert "publication_pending" in response["systemMessage"]


def test_relative_or_empty_directory_is_warned(history):
    for cwd in ("", "project"):
        response = run_hook(history, "claude", "UserPromptSubmit", cwd=cwd, prompt="visible")
        assert "denied" in response["systemMessage"]


def test_tied_source_roots_are_warned(history):
    root, project, config = history
    config["sources"]["twin"] = {"root": str(project), "writers": ["claude"]}
    (root / "config.json").write_text(json.dumps(config))
    response = run_hook(history, "claude", "UserPromptSubmit", prompt="visible")
    assert "denied" in response["systemMessage"]


def test_agent_inside_a_source_it_may_not_write_is_warned(history):
    root, _, config = history
    config["sources"]["agam"]["writers"] = ["codex"]
    (root / "config.json").write_text(json.dumps(config))
    response = run_hook(history, "cursor", "beforeSubmitPrompt", prompt="visible")
    assert "denied" in response["user_message"]
    response = run_hook(history, "claude", "Stop", last_assistant_message="visible")
    assert "denied" in response["systemMessage"]


def test_agent_denied_by_a_nested_source_is_warned_and_given_no_broader_history_when_the_prompt_names_no_source(history, nested):
    run_hook(history, "codex", "UserPromptSubmit", cwd=str(nested / "other"), prompt="broad-codex-sentinel")
    response = run_hook(history, "codex", "UserPromptSubmit", session_id="next-chat", turn_id="turn-2",
                        cwd=str(nested / "private" / "x"), prompt="nested-private-sentinel")
    assert "denied" in response["systemMessage"]
    assert "hookSpecificOutput" not in response
