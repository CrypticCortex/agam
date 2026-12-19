import json
import sqlite3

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
REAL_PROMPT = "84157dcd-ae97-4bd2-893b-726d2b45e5f0"
REAL_TRANSCRIPT = """\
{"type": "queue-operation", "operation": "enqueue", "sessionId": "f9208359-aae0-4e30-9b5f-09887800c251"}
{"type": "attachment", "isSidechain": false, "attachment": {"type": "hook_success"}}
{"type": "user", "uuid": "6e1696c1-e000-480a-a333-4165326b15da", "promptId": "84157dcd-ae97-4bd2-893b-726d2b45e5f0", "isSidechain": false, "message": {"role": "user", "content": "Also for this project: the release owner is Mira Okonkwo-Vale. Reply with exactly: noted"}}
{"type": "api-request-blob", "message": {"content": [{"type": "text", "text": "request context that was never a visible message"}]}}
{"type": "assistant", "uuid": "b28a1d68-9252-4513-979e-88d6e3c65b43", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]}}
{"type": "assistant", "uuid": "ba3cbfff-30d7-4d88-9c97-8e75cbb6dec6", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_014ptVf4YPCCqr1Yw3fSajW8", "name": "Write", "input": {}}]}}
{"type": "user", "uuid": "4e93783a-e069-45f6-aed1-77e36a2e0ae3", "promptId": "84157dcd-ae97-4bd2-893b-726d2b45e5f0", "isSidechain": false, "message": {"role": "user", "content": [{"tool_use_id": "toolu_014ptVf4YPCCqr1Yw3fSajW8", "type": "tool_result", "content": ""}]}}
{"type": "assistant", "uuid": "96706b7c-c2ab-46a9-9fe4-a56dc5d4ef87", "isSidechain": false, "message": {"role": "assistant", "content": [{"type": "text", "text": "noted"}]}}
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
