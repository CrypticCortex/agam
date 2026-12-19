import json
import sqlite3

import pytest

from tests.test_conversations import history, capture


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def ingest(history, path, agent="claude"):
    from agam.conversation_ingest import ingest_file
    return ingest_file(history[0], agent=agent, session_id="old-chat", cwd=str(history[1]), path=path, transcript_root=path.parent)


def test_short_historical_import_is_idempotent_and_incremental(history, tmp_path):
    from agam import conversations
    path = tmp_path / "chat.jsonl"
    records = [dict(type="user", uuid="u1", message={"content": "I rejected automatic deployment."}), dict(type="assistant", uuid="a1", message={"content": [{"type": "text", "text": "Keep approval."}, {"type": "thinking", "thinking": "hidden reasoning"}]})]
    write_jsonl(path, records)
    first = ingest(history, path)
    second = ingest(history, path)
    assert first["status"] == "ready"
    assert second["imported"] == 0
    records.append(dict(type="user", uuid="u2", message={"content": "I rejected automatic deployment."}))
    write_jsonl(path, records)
    assert ingest(history, path)["imported"] == 1
    results = conversations.search(history[0], agent="codex")
    assert len(results) == 3
    assert "hidden reasoning" not in json.dumps(results)


def test_partial_json_does_not_advance_past_incomplete_record(history, tmp_path):
    from agam import conversations
    path = tmp_path / "partial.jsonl"
    row = dict(type="user", uuid="u", message={"content": "Preserve unfinished work."})
    encoded = json.dumps(row) + "\n"
    path.write_text(encoded[:15])
    assert ingest(history, path)["status"] == "incomplete"
    path.write_text(encoded)
    assert ingest(history, path)["imported"] == 1
    assert len(conversations.search(history[0], agent="codex")) == 1


def test_hook_and_transcript_native_turn_identity_do_not_duplicate(history, tmp_path):
    from agam import conversations
    capture(history, turn_id="native", text="Same visible message.")
    path = tmp_path / "native.jsonl"
    write_jsonl(path, [dict(type="user", prompt_id="native", uuid="uuid", message={"content": "Same visible message."})])
    ingest(history, path)
    assert len(conversations.search(history[0], agent="codex")) == 1


def test_import_excludes_internal_and_tool_messages(history, tmp_path):
    from agam import conversations
    path = tmp_path / "internal.jsonl"
    write_jsonl(path, [dict(type="user", isSidechain=True, uuid="u", message={"content": "internal agent task"}), dict(type="user", isMeta=True, uuid="m", message={"content": "system reminder"}), dict(type="user", uuid="t", message={"content": [{"type": "tool_result", "content": "tool output"}]})])
    ingest(history, path)
    assert conversations.search(history[0], agent="codex") == []


def test_codex_import_uses_ui_events_only(history, tmp_path):
    from agam import conversations
    path = tmp_path / "codex.jsonl"
    write_jsonl(path, [dict(type="response_item", payload={"type": "message", "role": "user", "content": [{"type": "input_text", "text": "internal context"}]}), dict(type="event_msg", payload={"type": "user_message", "turn_id": "turn", "message": "Visible Codex preference."})])
    ingest(history, path, agent="codex")
    results = conversations.search(history[0], agent="claude")
    assert len(results) == 1
    assert results[0]["text"] == "Visible Codex preference."


def test_import_rejects_path_outside_trusted_transcript_root(history, tmp_path):
    from agam.conversation_ingest import ingest_file
    path = tmp_path / "outside.jsonl"
    path.write_text("private sentinel")
    result = ingest_file(history[0], agent="claude", session_id="s", cwd=str(history[1]), path=path, transcript_root=tmp_path / "allowed")
    assert result["status"] == "denied"
    assert not (history[0] / "private").exists()


def test_changed_consumed_prefix_is_reported_without_overwriting_evidence(history, tmp_path):
    path = tmp_path / "changed.jsonl"
    write_jsonl(path, [dict(type="user", uuid="u", message={"content": "Original text."})])
    ingest(history, path)
    write_jsonl(path, [dict(type="user", uuid="different", message={"content": "Replacement."})])
    assert ingest(history, path)["status"] == "source_changed"


# Trimmed from a real Claude Code 2.1.314 transcript (synthetic content): user
# records carry promptId, assistant records do not, each content block is its
# own record, and tool results arrive as user records with the same promptId.
REAL_PROMPT = "00000000-0000-4000-8000-00000000a001"
REAL_TRANSCRIPT = """\
{"type": "queue-operation", "operation": "enqueue", "sessionId": "00000000-0000-4000-8000-00000000b001"}
{"type": "attachment", "isSidechain": false, "attachment": {"type": "hook_success"}}
{"type": "user", "uuid": "00000000-0000-4000-8000-00000000c001", "promptId": "00000000-0000-4000-8000-00000000a001", "isSidechain": false, "message": {"role": "user", "content": "Also for this project: the release owner is Mira Okonkwo-Vale. Reply with exactly: noted"}}
{"type": "api-request-blob", "message": {"content": [{"type": "text", "text": "request context that was never a visible message"}]}}
{"type": "assistant", "uuid": "00000000-0000-4000-8000-00000000c002", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]}}
{"type": "assistant", "uuid": "00000000-0000-4000-8000-00000000c003", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_synthetic0001", "name": "Write", "input": {}}]}}
{"type": "user", "uuid": "00000000-0000-4000-8000-00000000c004", "promptId": "00000000-0000-4000-8000-00000000a001", "isSidechain": false, "message": {"role": "user", "content": [{"tool_use_id": "toolu_synthetic0001", "type": "tool_result", "content": ""}]}}
{"type": "assistant", "uuid": "00000000-0000-4000-8000-00000000c005", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "text", "text": "noted"}]}}
{"type": "system", "isSidechain": false, "subtype": "turn_duration"}
"""
REAL_USER = "Also for this project: the release owner is Mira Okonkwo-Vale. Reply with exactly: noted"


def hook(history, event, **fields):
    from agam.hooks.conversation_capture import handle
    payload = dict(hook_event_name=event, session_id="old-chat", cwd=str(history[1]))
    payload.update(fields)
    return handle(payload, agent="claude", root=history[0])


def turns(history):
    from agam import conversations
    return sorted((record["role"], record["turn_id"], record["text"]) for record in conversations.search(history[0], agent="codex"))


def test_import_reconciles_session_already_captured_by_live_hook(history, tmp_path):
    hook(history, "UserPromptSubmit", prompt_id=REAL_PROMPT, prompt=REAL_USER)
    hook(history, "Stop", prompt_id=REAL_PROMPT, last_assistant_message="noted")
    captured = turns(history)
    assert captured == [("assistant", REAL_PROMPT, "noted"), ("user", REAL_PROMPT, REAL_USER)]
    path = tmp_path / "real.jsonl"
    path.write_text(REAL_TRANSCRIPT)
    result = ingest(history, path)
    assert result["status"] == "ready"
    assert result["imported"] == 0
    assert turns(history) == captured


def test_import_only_real_transcript_stores_one_coherent_turn(history, tmp_path):
    path = tmp_path / "real.jsonl"
    path.write_text(REAL_TRANSCRIPT)
    result = ingest(history, path)
    assert result["status"] == "ready"
    assert turns(history) == [("assistant", REAL_PROMPT, "noted"), ("user", REAL_PROMPT, REAL_USER)]


def multi_text_turn():
    return [
        dict(type="user", uuid="u1", promptId="P1", isSidechain=False, message={"role": "user", "content": "please fix the parser"}),
        dict(type="assistant", uuid="a1", isSidechain=False, message={"role": "assistant", "content": [{"type": "text", "text": "Let me look at the parser first."}]}),
        dict(type="assistant", uuid="a2", isSidechain=False, message={"role": "assistant", "content": [{"type": "tool_use", "id": "x", "name": "Read", "input": {}}]}),
        dict(type="user", uuid="u2", promptId="P1", isSidechain=False, message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "..."}]}),
        dict(type="assistant", uuid="a3", isSidechain=False, message={"role": "assistant", "content": [{"type": "text", "text": "Fixed the parser; tests pass."}]}),
    ]


def test_import_after_hook_keeps_final_reply_of_a_multi_text_turn(history, tmp_path):
    hook(history, "UserPromptSubmit", prompt_id="P1", prompt="please fix the parser")
    hook(history, "Stop", prompt_id="P1", last_assistant_message="Fixed the parser; tests pass.")
    captured = turns(history)
    path = tmp_path / "multi.jsonl"
    write_jsonl(path, multi_text_turn())
    result = ingest(history, path)
    assert result["status"] == "ready"
    assert result["imported"] == 0
    assert turns(history) == captured == [("assistant", "P1", "Fixed the parser; tests pass."), ("user", "P1", "please fix the parser")]


def test_import_only_multi_text_turn_is_one_turn_with_the_final_reply(history, tmp_path):
    path = tmp_path / "multi.jsonl"
    write_jsonl(path, multi_text_turn())
    assert ingest(history, path)["status"] == "ready"
    assert turns(history) == [("assistant", "P1", "Fixed the parser; tests pass."), ("user", "P1", "please fix the parser")]


def test_incremental_import_keeps_the_turn_across_runs(history, tmp_path):
    path = tmp_path / "growing.jsonl"
    records = multi_text_turn()
    write_jsonl(path, records[:2])
    assert ingest(history, path)["imported"] == 2
    assert turns(history) == [("assistant", "P1", "Let me look at the parser first."), ("user", "P1", "please fix the parser")]
    write_jsonl(path, records)
    assert ingest(history, path)["imported"] == 1
    assert turns(history) == [("assistant", "P1", "Fixed the parser; tests pass."), ("user", "P1", "please fix the parser")]
    with sqlite3.connect(history[0] / "private" / "evidence.sqlite") as connection:
        rows = connection.execute("SELECT text,supersedes IS NOT NULL FROM events WHERE role='assistant' ORDER BY seq").fetchall()
    assert rows == [("Let me look at the parser first.", 0), ("Fixed the parser; tests pass.", 1)]


def test_missing_transcript_is_a_clean_error(history, tmp_path, capsys):
    from agam.history_cli import main
    result = ingest(history, tmp_path / "missing.jsonl")
    assert result["status"] == "incomplete" and result["imported"] == 0
    assert not (history[0] / "private").exists()
    code = main(["import", "--agent", "claude", "--root", str(history[0]), "--cwd", str(history[1]), "--session", "s",
                 "--file", str(tmp_path / "missing.jsonl"), "--transcript-root", str(tmp_path)])
    assert code != 0
    assert json.loads(capsys.readouterr().out)["reason"] == "source_unreadable"


def test_row_stored_under_older_redaction_rules_still_reconciles(history, tmp_path, monkeypatch):
    from agam import conversations
    current = conversations.redact
    monkeypatch.setattr(conversations, "redact", lambda text: text)
    assert capture(history, agent="cursor", turn_id="gen-1", text="set GITHUB_TOKEN=abc123 then rerun")["status"] == "ready"
    monkeypatch.setattr(conversations, "redact", current)
    path = tmp_path / "cursor.jsonl"
    write_jsonl(path, [dict(role="user", message={"content": "set GITHUB_TOKEN=abc123 then rerun"})])
    result = ingest(history, path, agent="cursor")
    assert result["status"] == "ready"
    # The import's own record of the same turn is the currently redacted revision.
    records = conversations.search(history[0], agent="codex")
    assert [(record["turn_id"], record["text"]) for record in records] == [("gen-1", "set GITHUB_TOKEN=[REDACTED] then rerun")]


def typed(prompt_id, content, **fields):
    return dict(type="user", promptId=prompt_id, isSidechain=False, message={"role": "user", "content": content}, **fields)


def reply(text):
    return dict(type="assistant", isSidechain=False, message={"role": "assistant", "content": [{"type": "text", "text": text}]})


def hook_turns(history, *turns):
    for prompt_id, prompt, answer in turns:
        hook(history, "UserPromptSubmit", prompt_id=prompt_id, prompt=prompt)
        hook(history, "Stop", prompt_id=prompt_id, last_assistant_message=answer)


SUMMARY = "This session is being continued from a previous conversation that ran out of context."


@pytest.mark.parametrize("records,expected", [
    ([typed("P1", "fix the bug"), reply("Looking."), typed("P1", "[Request interrupted by user]")],
     [("assistant", "P1", "Looking."), ("user", "P1", "fix the bug")]),
    ([typed("P1", "fix the bug"), reply("Looking."), typed("P1", [{"type": "text", "text": "[Request interrupted by user for tool use]"}])],
     [("assistant", "P1", "Looking."), ("user", "P1", "fix the bug")]),
    ([typed("P1", "fix the bug"), reply("Done."), typed("P1", SUMMARY, isCompactSummary=True)],
     [("assistant", "P1", "Done."), ("user", "P1", "fix the bug")]),
    ([typed("P1", "fix the bug"), reply("step 1"), typed("P9", SUMMARY, isCompactSummary=True), reply("Done.")],
     [("assistant", "P1", "Done."), ("user", "P1", "fix the bug")]),
    ([typed("P1", "first q"), reply("first a"), typed("P2", SUMMARY, isCompactSummary=True), typed("P2", "second q"), reply("second a")],
     [("assistant", "P1", "first a"), ("assistant", "P2", "second a"), ("user", "P1", "first q"), ("user", "P2", "second q")]),
])
@pytest.mark.parametrize("hooked", [False, True])
def test_records_the_user_did_not_type_are_not_imported_as_prompts(history, tmp_path, records, expected, hooked):
    if hooked:
        hook_turns(history, *[(turn, user, answer) for role, turn, user in expected if role == "user"
                               for other, same, answer in expected if other == "assistant" and same == turn])
    path = tmp_path / "chat.jsonl"
    write_jsonl(path, records)
    result = ingest(history, path)
    assert result["status"] == "ready"
    assert turns(history) == expected
    if hooked:
        assert result["imported"] == 0


@pytest.mark.parametrize("echo", [
    "<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args></command-args>",
    "<command-message>review is running</command-message>",
    "<local-command-stdout>Set model to synthetic</local-command-stdout>",
    "<local-command-caveat>Caveat: synthetic local command output</local-command-caveat>",
])
def test_slash_command_echoes_are_not_imported_as_prompts(history, tmp_path, echo):
    path = tmp_path / "chat.jsonl"
    write_jsonl(path, [typed("P1", "fix the bug"), reply("Done."), typed("P1", echo)])
    assert ingest(history, path)["status"] == "ready"
    assert turns(history) == [("assistant", "P1", "Done."), ("user", "P1", "fix the bug")]


def test_slash_command_with_its_own_prompt_id_does_not_take_over_the_previous_reply(history, tmp_path):
    path = tmp_path / "chat.jsonl"
    write_jsonl(path, [typed("P1", "fix the bug"), reply("Done."),
                       typed("P2", "<command-message>review</command-message>\n<command-name>/review</command-name>"), reply("Review: fine.")])
    assert ingest(history, path)["status"] == "ready"
    assert turns(history) == [("assistant", "P1", "Done."), ("assistant", "P2", "Review: fine."), ("user", "P1", "fix the bug")]


def cli_import(history, path, agent="claude", cwd=None):
    from agam.history_cli import main
    return main(["import", "--agent", agent, "--root", str(history[0]), "--cwd", cwd or str(history[1]), "--session", "old-chat",
                 "--file", str(path), "--transcript-root", str(path.parent)])


def test_import_exit_code_is_zero_only_for_success(history, tmp_path, capsys, monkeypatch):
    from agam import conversations
    path = tmp_path / "chat.jsonl"
    write_jsonl(path, [dict(type="user", uuid="u", message={"content": "Original text."})])
    assert cli_import(history, path, cwd=str(tmp_path / "elsewhere")) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "denied"
    assert cli_import(history, path) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    write_jsonl(path, [dict(type="user", uuid="different", message={"content": "Replacement."})])
    assert cli_import(history, path) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "source_changed"
    other = tmp_path / "other.jsonl"
    write_jsonl(other, [dict(type="user", uuid="x", message={"content": "Not what was captured."})])
    assert cli_import(history, other) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "reconciliation_required"
    partial = tmp_path / "partial.jsonl"
    partial.write_text('{"type": "user"')
    assert cli_import(history, partial) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "incomplete"
    monkeypatch.setattr(conversations, "publish_pending", lambda root: (_ for _ in ()).throw(OSError("synthetic")))
    fresh = tmp_path / "fresh.jsonl"
    write_jsonl(fresh, [dict(type="assistant", uuid="a", message={"content": [{"type": "text", "text": "A reply."}]})])
    assert cli_import(history, fresh) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "captured"
    root, _, config = history
    config["agents"]["claude"]["capture"] = False
    (root / "config.json").write_text(json.dumps(config))
    assert cli_import(history, fresh) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
