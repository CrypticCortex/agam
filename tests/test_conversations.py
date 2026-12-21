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


@pytest.fixture
def nested(history, tmp_path):
    """A broad source shared by claude and codex, with a claude-only source nested inside it."""
    root, _, config = history
    projects = tmp_path / "projects"
    (projects / "private" / "x").mkdir(parents=True)
    (projects / "other").mkdir()
    config["sources"] = {
        "shared": {"root": str(projects), "writers": ["claude", "codex"]},
        "private": {"root": str(projects / "private"), "writers": ["claude"]},
    }
    config["profiles"] = {
        "team": {"sources": ["shared"], "readers": ["claude", "codex", "cursor"]},
        "solo": {"sources": ["shared", "private"], "readers": ["claude"]},
    }
    config["agents"]["claude"]["profile"] = "solo"
    config["agents"]["codex"]["profile"] = "team"
    config["agents"]["cursor"]["profile"] = "team"
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return projects


def test_nested_source_without_writer_denies_instead_of_falling_back_to_broader_source(history, nested):
    from agam import conversations

    result = capture(history, agent="codex", cwd=str(nested / "private" / "x"), text="nested-private-sentinel")
    assert result["status"] == "denied"
    assert conversations.search(history[0], agent="codex", query="nested-private-sentinel") == []
    assert conversations.search(history[0], agent="claude", query="nested-private-sentinel") == []


def test_nested_source_still_resolves_for_its_writer(history, nested):
    from agam import conversations

    assert capture(history, agent="claude", cwd=str(nested / "private" / "x"), text="nested-claude-sentinel")["status"] == "ready"
    records = conversations.search(history[0], agent="claude", query="nested-claude-sentinel")
    assert [record["source_id"] for record in records] == ["private"]
    assert conversations.search(history[0], agent="codex", query="nested-claude-sentinel") == []


def test_broader_source_still_resolves_outside_the_nested_source(history, nested):
    from agam import conversations

    assert capture(history, agent="codex", cwd=str(nested / "other"), text="broad-codex-sentinel")["status"] == "ready"
    records = conversations.search(history[0], agent="codex", query="broad-codex-sentinel")
    assert [record["source_id"] for record in records] == ["shared"]


@pytest.mark.parametrize("second_writers", [["claude", "codex"], ["claude"]])
def test_equally_specific_sources_are_ambiguous(tmp_path, second_writers):
    from agam import conversations

    policy = {"sources": {
        "first": {"root": str(tmp_path), "writers": ["codex"]},
        "second": {"root": str(tmp_path), "writers": second_writers},
    }}
    assert conversations._source(policy, "codex", str(tmp_path / "x")) is None


@pytest.mark.parametrize("source_root", ["//", "//x", "///x"])
def test_source_root_with_a_doubled_leading_slash_invalidates_the_policy(history, source_root):
    from agam import conversations

    root, _, config = history
    config["sources"]["shadow"] = {"root": source_root, "writers": ["codex"]}
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    assert conversations.load_policy(root) is None


def test_filesystem_root_source_covers_every_directory_below_more_specific_ones(history, tmp_path):
    from agam import conversations
    from agam.continuity import _project
    from agam.hooks.conversation_capture import _outside_every_source

    root, project, config = history
    config["sources"]["everything"] = {"root": "/", "writers": ["codex"]}
    config["profiles"]["shared"]["sources"].append("everything")
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    policy = conversations.load_policy(root)
    assert policy is not None
    outside = str(tmp_path / "unrelated")
    assert conversations._source(policy, "codex", outside) == "everything"
    assert conversations._source(policy, "codex", "/") == "everything"
    assert conversations._source(policy, "codex", str(project / "x")) == "agam"
    assert _project(policy, "codex", outside, "") == ("everything", [])
    assert _project(policy, "codex", str(project), "") == ("agam", [])
    assert not _outside_every_source(policy, outside) and not _outside_every_source(policy, "/")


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




PEM_BLOCK = "-----BEGIN RSA PRIVATE KEY-----\nMIIsyntheticBODY\n-----END RSA PRIVATE KEY-----"
PGP_BLOCK = "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBsyntheticPGP\n-----END PGP PRIVATE KEY BLOCK-----"
UNTERMINATED_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEsynthetic"

# (text, secret): every piece of the secret must be gone after redaction.
MUST_REDACT = [
    ("password=hunter2", "hunter2"),
    ("PASSWORD: hunter2", "hunter2"),
    ('"password":"hunter2x"', "hunter2x"),
    ('{"password": "hunter2secret"}', "hunter2secret"),
    ("pwd=hunter2", "hunter2"),
    ("passwd: hunter2", "hunter2"),
    ("api_key=abc123", "abc123"),
    ("apikey: abc123", "abc123"),
    ("API-KEY: abc123", "abc123"),
    ("X-Api-Key: abc123", "abc123"),
    ("x-auth-token: abc123", "abc123"),
    ("token=abc123", "abc123"),
    ("access_token=abc123", "abc123"),
    ("refresh_token: abc123", "abc123"),
    ('ACCESS_TOKEN="abc def"', "abc def"),
    ("SECRET_KEY='abc'", "abc"),
    ("private_key: abc123", "abc123"),
    ("aws_secret_access_key = abc123", "abc123"),
    ("AWS_SECRET_ACCESS_KEY=abc123", "abc123"),
    ("client_secret=abc123", "abc123"),
    ("export FOO_SECRET=abc123", "abc123"),
    ("export DB_PASSWORD=pw123", "pw123"),
    ("GITHUB_TOKEN=abcdef123456", "abcdef123456"),
    ("SECRET_KEY_BASE=abc", "abc"),
    ("STRIPE_SECRET_KEY_LIVE=abc", "abc"),
    ("GITHUB_TOKEN_2=abc", "abc"),
    ("PASSWORD_PROD=abc", "abc"),
    ("TOKEN_PROD=abc", "abc"),
    ("API_KEY_PROD=abc", "abc"),
    ("AUTH_TOKEN_V2=abc", "abc"),
    ("DATABASE_PASSWORD_ENCRYPTED=abc", "abc"),
    ("password_confirmation: abc", "abc"),
    ("password_digest=abc", "abc"),
    ("password_hash=abc", "abc"),
    ("ADMIN_PASSWORD=x9", "x9"),
    ("MIN_PASSWORD=x9", "x9"),
    ("min_password=abc", "abc"),
    ("max-password=abc", "abc"),
    ("my_max_token=abc", "abc"),
    ("MAX_TOKEN_SECRET=x9", "x9"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ('{"Authorization": "Bearer sekrit"}', "sekrit"),
    ("{'Authorization': 'Bearer sekrit'}", "sekrit"),
    ("Authorization: Token sekrit", "sekrit"),
    ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ('authorization: bearer "abc"', "abc"),
    ("Authorization: Bearer 'abc'", "abc"),
    ("--password sekrit", "sekrit"),
    ("--admin-password=x9", "x9"),
    ("mysql://root:pw@db", "pw"),
    ("https://user:pw@host/path?x=1", "pw"),
    ("postgres://user:pw123@host/db", "pw123"),
    ("postgres://user:ab/cd+ef@host", "ab/cd+ef"),
    ("postgres://user:p@ss@host/db", "p@ss"),
    ("mysql://u:pa?ss@h/db", "pa?ss"),
    ("postgres://user:p#ss@host/db", "p#ss"),
    ("redis://:sekritpass@cache:6379", "sekritpass"),
    ('{"token":"abc123","n":1}', "abc123"),
    (PEM_BLOCK, "MIIsyntheticBODY"),
    (UNTERMINATED_KEY, "b3BlbnNzaC1rZXktdjEsynthetic"),
    (PGP_BLOCK, "lQOYBsyntheticPGP"),
    # Kept from earlier suites.
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY", "wJalrXUtnFEMI"),
    ("{'api_key': 'abc def'}", "abc def"),
    ("PGPASSWORD=sekrit psql", "sekrit"),
    ("ADMIN_TOKEN=sekrit", "sekrit"),
    ("--admin-password sekrit", "sekrit"),
    ("--api-key abc", "abc"),
    ("Authorization: sekrit", "sekrit"),
    ("Authorization: Negotiate sekrit", "sekrit"),
    ("Bearer eyJhbGciOiJIUzI1NiJ9.synthetic", "eyJhbGciOiJIUzI1NiJ9.synthetic"),
    # A quoted value runs to its closing quote, across lines.
    ('password="line1\nline2"', "line1\nline2"),
    ("SECRET_KEY='a1\nb2'", "a1\nb2"),
    ('--password "a1\nb2"', "a1\nb2"),
    # An unquoted value ends only at whitespace , ; and keeps closing brackets only at its end.
    ("password=p)ss", "p)ss"),
    # A backslash-escaped quote does not close a quoted value.
    ('"password": "ab\\"cd"', 'ab\\"cd'),
    # A scheme word inside a named value does not end it.
    ("x-auth-token: Bearer abc", "abc"),
    ("token: Basic dXNlcg==", "dXNlcg=="),
    ("api_key = Token abc", "abc"),
    # Authorization and bare Bearer values end the same way as named values.
    ("Authorization: Bearer p)ss", "p)ss"),
    ("Authorization: Basic ab)cd==", "ab)cd=="),
    ("call(Authorization: Bearer abcdefghijklmnop)", "abcdefghijklmnop"),
]

# These legitimately consume the text that follows them.
_CONSUMES_TAIL = {UNTERMINATED_KEY, "Authorization: sekrit"}

MUST_NOT_CHANGE = [
    "token_count: 4096", "max_token=4096", "max_tokens: 4096", "tokens=5", "prompt_token_budget = 8192",
    "password_min_length: 12", "secret_name: my-app-secret", "api_key_env: OPENAI_API_KEY",
    "csrf_token_header: X-CSRF-Token", '{"token_usage":{"input":10,"output":20}}', "api_key_id=abc",
    "secretary: Bob", "tokenizer: bpe", "passport: x", "monkey=1", "keyboard: us", "primary_key: id", "key: value",
    "admin@example.com", "http://example.com/a@b", "http://host:8080?u=@x", "http://localhost:3000/@vite/client",
    "https://registry.npmjs.org:443/@types/node", "http://127.0.0.1:8000/users/@me", "git@github.com:org/repo.git",
    "ssh://git@host:22/repo.git", "12:30:45", "def get_token(self):", "foo_token bar", "client_secret rotation",
    "the user_token value", "def fn(auth_token str)", "access_token is valid",
    # Kept from earlier suites.
    "max_tokens: 4096 and tokens=5", "see https://example.com/a:b and mail me@example.com", "my password is hunter2",
    "the secretary: Bob",
    # Documented gap: a non-flag name and value separated only by a space are not redacted.
    "client_secret sekrit",
]

ACCEPTED_OVER_REDACTION = [
    "token = tokens[i]", "token: str", "secret: bool", "password: Optional[str] = None", 'if password == "":',
    "the token: it expires hourly", "id-token: write",
]


@pytest.mark.parametrize("text,secret", MUST_REDACT)
def test_secret_values_are_redacted_completely(text, secret):
    from agam import conversations
    for sample in (text, "before " + text + " after"):
        redacted = conversations.redact(sample)
        assert "[REDACTED" in redacted, redacted
        for piece in secret.split():
            assert piece not in redacted, redacted
    assert conversations.redact("before " + text).startswith("before ")
    if text not in _CONSUMES_TAIL:
        assert conversations.redact("before " + text + " after").endswith(" after")


@pytest.mark.parametrize("text", MUST_NOT_CHANGE)
def test_ordinary_text_is_not_changed(text):
    from agam import conversations
    assert conversations.redact(text) == text
    assert conversations.redact("before " + text + " after") == "before " + text + " after"


@pytest.mark.parametrize("text,expected", [
    ('{"token":"abc123","n":1}', '{"token":[REDACTED],"n":1}'),
    ("postgres://user:p@ss@host/db", "postgres://user:[REDACTED]@host/db"),
    ("mysql://u:pa?ss@h/db", "mysql://u:[REDACTED]@h/db"),
    ("redis://:sekritpass@cache:6379", "redis://:[REDACTED]@cache:6379"),
    ("a " + PEM_BLOCK + " b", "a [REDACTED PRIVATE KEY] b"),
    ("a " + UNTERMINATED_KEY + " tail", "a [REDACTED PRIVATE KEY]"),
    ("a " + PGP_BLOCK + " b", "a [REDACTED PRIVATE KEY] b"),
    ("Authorization: Bearer abc.def.ghi", "Authorization: Bearer [REDACTED]"),
    ('authorization: bearer "abc"', 'authorization: bearer "[REDACTED]"'),
    ("--password sekrit next", "--password [REDACTED] next"),
    ("x=password=abc", "x=password=[REDACTED]"),
    ('{"token_usage":{"password":"abc"}}', '{"token_usage":{"password":[REDACTED]}}'),
    ("password=p)ss", "password=[REDACTED]"),
    ("fn(password=x)", "fn(password=[REDACTED])"),
    ("{token:abc}", "{token:[REDACTED]}"),
    ('"password": "ab\\"cd", "n": 1', '"password": [REDACTED], "n": 1'),
    ("x-auth-token: Bearer abc", "x-auth-token: Bearer [REDACTED]"),
    ("token: Basic dXNlcg== next", "token: Basic [REDACTED] next"),
    ("Authorization: Bearer p)ss", "Authorization: Bearer [REDACTED]"),
    ("Authorization: Basic ab)cd==", "Authorization: Basic [REDACTED]"),
    ("call(Authorization: Bearer abcdefghijklmnop)", "call(Authorization: Bearer [REDACTED])"),
    ("call(Bearer abcdefghijklmnop)", "call(Bearer [REDACTED])"),
    ("Bearer abcdefgh)ijklmnop", "Bearer [REDACTED]"),
    ('Authorization: "Bearer a\\"b"', 'Authorization: "Bearer [REDACTED]"'),
])
def test_redaction_keeps_the_surrounding_structure(text, expected):
    from agam import conversations
    assert conversations.redact(text) == expected


_ALL_SHAPES = [text for text, _ in MUST_REDACT] + MUST_NOT_CHANGE + ACCEPTED_OVER_REDACTION
_PAIR_SOURCE = ["password=hunter2", '{"password": "hunter2secret"}', "--password sekrit", "Authorization: Bearer abc.def.ghi",
                "postgres://user:p@ss@host/db", UNTERMINATED_KEY, "token_count: 4096", "http://localhost:3000/@vite/client",
                "token = tokens[i]", 'if password == "":']
# Found by fuzzing: a later Bearer's [REDACTED] inside an earlier Bearer's quoted value.
_FUZZ_FOUND = ['\'Bearer "a_secret\tBearer ?"@@Authorization: "',
               ']Bearer "Bearer password=-----BEGIN PRIVATE KEY-----;password=)',
               '://Bearer "Bearer 1234567-----BEGIN PRIVATE KEY-----token -----BEGIN PRIVATE KEY-----),']


@pytest.mark.parametrize("text", _ALL_SHAPES + _FUZZ_FOUND + [a + " " + b for a in _PAIR_SOURCE for b in _PAIR_SOURCE])
def test_redaction_is_stable_when_applied_again(text):
    from agam import conversations
    once = conversations.redact(text)
    assert conversations.redact(once) == once


@pytest.mark.parametrize("unit", ["-----BEGIN ", "-----BEGIN RSA PRIVATE KEY-----", "://", "://a:", "@", ":", "=", "_", "--",
                                  "token_", "password ", '"', " ", "\n", "Bearer ", 'password="\\"\n', "password=\\\"",
                                  "token: Bearer \n", "password=)", "Authorization: Bearer ",
                                  'Authorization: "', 'Authorization: Bearer "\\"\n', "Bearer a)",
                                  'Bearer "', 'Bearer "\\"', 'Bearer "a\n'])
def test_redaction_of_adversarial_input_is_linear(unit):
    import time
    from agam import conversations
    text = (unit * (1024 * 1024 // len(unit) + 1))[:1024 * 1024]
    started = time.perf_counter()
    conversations.redact(text)
    assert time.perf_counter() - started < 5
