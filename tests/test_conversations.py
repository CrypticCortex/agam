import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "history"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    agents = ["claude", "codex", "cursor"]
    config = {
        "version": 1,
        "sources": {"agam": {"root": str(project), "writers": agents}},
        "profiles": {"shared": {"sources": ["agam"], "readers": agents}},
        "agents": {agent: {"capture": True, "recall": True, "profile": "shared"} for agent in agents},
    }
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    # load_policy rejects a group-writable policy; do not depend on the host umask.
    (root / "config.json").chmod(0o644)
    return root, project, config


def capture(history, **changes):
    from agam import conversations

    root, project, _ = history
    event = {
        "agent": "claude", "session_id": "old-chat", "turn_id": "turn-1",
        "role": "user", "text": "Agam must remember ordinary discussions.",
        "cwd": str(project),
    }
    event.update(changes)
    return conversations.capture(root, **event)


def test_short_discussion_is_immediately_searchable_by_another_agent(history):
    from agam import conversations

    result = capture(history)
    records = conversations.search(history[0], agent="codex", query="ordinary")
    assert result["status"] == "ready"
    assert len(records) == 1
    assert records[0]["text"] == "Agam must remember ordinary discussions."
    assert records[0]["source_agent"] == "claude"
    assert records[0]["event_id"] == result["event_id"]


def test_duplicate_delivery_and_identical_text_in_distinct_turns(history):
    from agam import conversations

    first = capture(history)
    replay = capture(history)
    second = capture(history, turn_id="turn-2")
    other_agent = capture(history, agent="cursor")
    assert replay["event_id"] == first["event_id"]
    assert len({first["event_id"], second["event_id"], other_agent["event_id"]}) == 3
    assert len(conversations.search(history[0], agent="codex", query="ordinary")) == 3


def test_changed_response_replaces_search_result_without_reverting_on_retry(history):
    from agam import conversations

    original = capture(history, role="assistant", text="The deployment succeeded.")
    revised = capture(history, role="assistant", text="The deployment is unverified.")
    capture(history, role="assistant", text="The deployment succeeded.")
    records = conversations.search(history[0], agent="codex", query="deployment")
    assert len(records) == 1
    assert records[0]["text"] == "The deployment is unverified."
    assert records[0]["supersedes"] == original["event_id"]
    assert records[0]["event_id"] == revised["event_id"]


def test_disabled_capture_does_not_create_private_storage(history):
    from agam import conversations

    root, _, config = history
    config["agents"]["codex"]["capture"] = False
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    assert capture(history, agent="codex")["status"] == "disabled"
    assert not (root / "private").exists()


def test_missing_policy_is_disabled_without_creating_storage(tmp_path):
    from agam import conversations

    root = tmp_path / "absent"
    result = conversations.capture(root, agent="codex", session_id="s", turn_id="t", role="user", text="secret", cwd=str(tmp_path))
    assert result["status"] == "disabled"
    assert conversations.search(root, agent="codex", query="secret") == []
    assert not root.exists()


def test_source_policy_prevents_cross_project_release(history, tmp_path):
    from agam import conversations

    root, _, config = history
    private_project = tmp_path / "private-project"
    private_project.mkdir()
    config["sources"]["private-project"] = {"root": str(private_project), "writers": ["claude"]}
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    result = capture(history, cwd=str(private_project), text="restricted-sentinel")
    assert result["status"] == "captured"
    assert conversations.search(root, agent="codex", query="restricted-sentinel") == []
    assert capture(history, cwd=str(tmp_path / "unknown"))["status"] == "denied"


def test_credentials_are_redacted_before_persistence(history):
    from agam import conversations

    capture(history, text="Remember password=ultra-secret-value and token=hidden-token-value for the demo.")
    records = conversations.search(history[0], agent="codex", query="demo")
    assert "ultra-secret-value" not in records[0]["text"]
    assert "hidden-token-value" not in records[0]["text"]
    with sqlite3.connect(history[0] / "private" / "evidence.sqlite") as connection:
        bodies = connection.execute("SELECT text FROM events").fetchall()
    assert all("ultra-secret-value" not in body and "hidden-token-value" not in body for (body,) in bodies)


def test_publication_failure_preserves_capture_for_retry(history, monkeypatch):
    from agam import conversations

    publish = conversations.publish_pending
    def unavailable(*args, **kwargs):
        raise OSError("synthetic unavailable publisher")
    monkeypatch.setattr(conversations, "publish_pending", unavailable)
    result = capture(history)
    assert result["status"] == "captured"
    with sqlite3.connect(history[0] / "private" / "evidence.sqlite") as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    monkeypatch.setattr(conversations, "publish_pending", publish)
    conversations.publish_pending(history[0])
    assert len(conversations.search(history[0], agent="codex", query="ordinary")) == 1


def test_concurrent_capture_preserves_all_distinct_turns(history):
    from agam import conversations

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda number: capture(history, turn_id=f"turn-{number}"), range(12)))
    conversations.publish_pending(history[0])
    assert len({result["event_id"] for result in results}) == 12
    assert len(conversations.search(history[0], agent="codex", query="ordinary", limit=20)) == 12


def test_reader_never_opens_private_archive(history, monkeypatch):
    from agam import conversations

    capture(history)
    connect = sqlite3.connect
    def guarded(database, *args, **kwargs):
        assert str(history[0] / "private" / "evidence.sqlite") not in str(database), "reader opened private archive"
        return connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", guarded)
    assert conversations.search(history[0], agent="codex", query="ordinary")


@pytest.mark.parametrize("field,value", [("role", "system"), ("role", "developer"), ("role", "thought"), ("session_id", ""), ("turn_id", ""), ("text", "")])
def test_invalid_visible_events_are_rejected_before_writing(history, field, value):
    result = capture(history, **{field: value})
    assert result["status"] == "invalid"
    assert not (history[0] / "private").exists()


def test_writer_does_not_downgrade_an_unknown_database_schema(history):
    capture(history)
    path = history[0] / "private" / "evidence.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="schema"):
        capture(history, turn_id="new-turn")
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 99
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_unknown_agent_type_fails_closed(history):
    assert capture(history, agent=[])['status'] == "disabled"


def test_reader_rechecks_source_membership_inside_authorized_view(history):
    from agam import conversations

    capture(history)
    path = history[0] / "authorized" / "shared" / "history.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO events(event_id,message_key,source_id,source_agent,session_id,turn_id,role,text,recorded_at) VALUES('forged','forged','never-approved','claude','x','x','user','forged-private-sentinel','t')")
    assert conversations.search(history[0], agent="codex", query="forged-private-sentinel") == []


def test_policy_change_during_read_prevents_release(history, monkeypatch):
    from agam import conversations

    capture(history)
    root, _, config = history
    connect = conversations._connect
    def changed_policy(path, **kwargs):
        connection = connect(path, **kwargs)
        config["profiles"]["shared"]["readers"] = ["claude"]
        (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return connection
    monkeypatch.setattr(conversations, "_connect", changed_policy)
    assert conversations.search(root, agent="codex", query="ordinary") == []


def test_policy_symlink_is_rejected(history):
    root = history[0]
    path = root / "config.json"
    original = root / "original.json"
    path.rename(original)
    path.symlink_to(original)
    assert capture(history)["status"] == "disabled"
    assert not (root / "private").exists()


def test_world_writable_policy_is_rejected(history):
    (history[0] / "config.json").chmod(0o666)
    assert capture(history)["status"] == "disabled"
    assert not (history[0] / "private").exists()



def test_private_archive_does_not_duplicate_search_index(history):
    from agam import conversations
    capture(history)
    with sqlite3.connect(history[0] / "private" / "evidence.sqlite") as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='events_fts'").fetchone() is None
    assert conversations.search(history[0], agent="codex", query="ordinary")


def test_evidence_identifier_retrieves_complete_omitted_message(history):
    from agam import conversations
    body = "Agam qualifier " + "word " * 2000 + "only after approval."
    result = capture(history, text=body)
    records = conversations.search(history[0], agent="codex", event_id=result["event_id"])
    assert len(records) == 1 and records[0]["text"] == body


@pytest.mark.parametrize("text,secret", [
    ("GITHUB_TOKEN=abcdef123456", "abcdef123456"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY", "wJalrXUtnFEMI"),
    ("export DB_PASSWORD=pw123", "pw123"),
    ('{"password": "hunter2secret"}', "hunter2secret"),
    ("{'api_key': 'abc def'}", "abc def"),
    ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("postgres://user:pw123@host/db", "pw123"),
])
def test_common_credential_shapes_are_redacted(text, secret):
    from agam import conversations
    redacted = conversations.redact("before " + text + " after")
    assert secret not in redacted
    assert "[REDACTED]" in redacted
    assert redacted.startswith("before ") and redacted.endswith(" after")


@pytest.mark.parametrize("text", [
    "max_tokens: 4096 and tokens=5",
    "see https://example.com/a:b and mail me@example.com",
    "my password is hunter2",
    "the secretary: Bob",
])
def test_redaction_leaves_lookalike_prose_alone(text):
    from agam import conversations
    assert conversations.redact(text) == text


REDACTED_SHAPES = [
    ('{"Authorization": "Bearer sekrit"}', "sekrit"),
    ("{'Authorization': 'Bearer sekrit'}", "sekrit"),
    ("Authorization: Token sekrit", "sekrit"),
    ("redis://:sekritpass@cache:6379", "sekritpass"),
    ("postgres://user:ab/cd+ef@host", "ab/cd+ef"),
    ("--password sekrit", "sekrit"),
    ("client_secret sekrit", "sekrit"),
    ("PGPASSWORD=sekrit psql", "sekrit"),
    ("ADMIN_PASSWORD=sekrit", "sekrit"),
    ("ADMIN_TOKEN=sekrit", "sekrit"),
    ("--admin-password sekrit", "sekrit"),
    ("postgres://user:p#ss@host/db", "p#ss"),
]

UNCHANGED_SHAPES = [
    "token_count: 4096",
    "max_token=4096",
    "prompt_token_budget = 8192",
    "password_min_length: 12",
    "secret_name: my-app-secret",
    "api_key_env: OPENAI_API_KEY",
    "csrf_token_header: X-CSRF-Token",
    '{"token_usage":{"input":10,"output":20}}',
    "http://host:8080?u=@x",
    "max_tokens: 4096",
    "tokens=5",
    "secretary: Bob",
    "admin@example.com",
    "http://example.com/a@b",
]


@pytest.mark.parametrize("text,secret", REDACTED_SHAPES)
def test_more_credential_shapes_are_redacted(text, secret):
    from agam import conversations
    redacted = conversations.redact("before " + text + " after")
    assert secret not in redacted
    assert "[REDACTED]" in redacted
    assert redacted.startswith("before ") and redacted.endswith(" after")


def test_url_password_containing_at_sign_is_redacted_completely():
    from agam import conversations
    assert conversations.redact("postgres://user:p@ss@host/db") == "postgres://user:[REDACTED]@host/db"


@pytest.mark.parametrize("text", UNCHANGED_SHAPES)
def test_configuration_names_and_addresses_are_not_redacted(text):
    from agam import conversations
    assert conversations.redact(text) == text
    assert conversations.redact("before " + text + " after") == "before " + text + " after"


@pytest.mark.parametrize("text", [text for text, _ in REDACTED_SHAPES] + UNCHANGED_SHAPES + [
    '{"password": "hunter2secret"}', "GITHUB_TOKEN=abcdef123456", "postgres://user:p@ss@host/db"])
def test_redaction_is_stable_when_applied_again(text):
    from agam import conversations
    once = conversations.redact(text)
    assert conversations.redact(once) == once


def test_private_key_redaction_is_linear_and_keeps_block_semantics():
    import time
    from agam import conversations
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIsynthetic\n-----END RSA PRIVATE KEY-----"
    assert conversations.redact("a " + block + " b") == "a [REDACTED PRIVATE KEY] b"
    unterminated = "a -----BEGIN RSA PRIVATE KEY-----\nMIIsynthetic tail"
    assert conversations.redact(unterminated) == unterminated
    started = time.perf_counter()
    conversations.redact("-----BEGIN RSA PRIVATE KEY-----" * 33825)
    assert time.perf_counter() - started < 5
