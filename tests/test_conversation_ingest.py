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
