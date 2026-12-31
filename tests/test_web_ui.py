"""The local web UI: access rules, read-only data, and the user service."""

from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from agam.web import auth, data, server, service

SCHEMA = Path(__file__).parents[1] / "knowledge" / "graph-schema.sql"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("AGAM_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(data, "_cache", {})
    monkeypatch.setattr(data, "_scheduler", lambda: (True, ""))
    root = tmp_path / ".agam"
    (root / "knowledge").mkdir(parents=True)
    with sqlite3.connect(root / "knowledge" / "graph.db") as graph:
        graph.executescript(SCHEMA.read_text())
        graph.executemany(
            "INSERT INTO entities(id,name,type,description,created,updated) VALUES(?,?,?,?,?,?)",
            [
                (1, "use-wal", "lesson", "Open SQLite in 100% WAL mode", "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"),
                (2, "agam", "project", "<script>alert(1)</script>", "1767225600", "1767225600"),
            ],
        )
        graph.execute(
            "INSERT INTO relationships(source_id,target_id,relation,created) VALUES(1,2,'learned_in','x')"
        )
        graph.executemany(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(1,?,?,'x')",
            [("source-agent", "codex"), ("status", "obsolete"), ("severity", "high")],
        )
    graph.close()
    return tmp_path


@pytest.fixture
def client(home):
    with running_client() as request:
        yield request


@contextmanager
def running_client():
    running = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=running.serve_forever, args=(0.02,), daemon=True).start()
    port = running.server_address[1]

    def request(path, *, method="GET", key=True, **headers):
        if key:
            token = auth.session_token(auth.load_key(create=True))
            headers.setdefault("Authorization", f"Bearer {token}")
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        connection.putrequest(method, path, skip_host=True)
        connection.putheader("Host", headers.pop("Host", f"127.0.0.1:{port}"))
        for name, value in headers.items():
            connection.putheader(name.replace("_", "-"), value)
        connection.endheaders()
        reply = connection.getresponse()
        body = reply.read()
        connection.close()
        return reply, body

    request.port = port
    request.instance = running.instance
    try:
        yield request
    finally:
        running.shutdown()
        running.server_close()


@pytest.mark.parametrize("name", sorted(data.READERS))
def test_every_reader_needs_the_browser_key(client, name):
    auth.load_key(create=True)
    reply, body = client(f"/api/{name}", key=False)
    assert reply.status == 401
    assert json.loads(body) == {"error": "locked"}


def test_missing_key_file_locks_the_ui(client):
    reply, _ = client("/api/home", key=False, Authorization="Bearer ")
    assert reply.status == 401


@pytest.mark.parametrize("host", ["evil.example", "evil.example:24260", ""])
def test_rebound_host_is_rejected(client, host):
    assert client("/", Host=host)[0].status == 403
    assert client("/api/home", Host=host)[0].status == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_server_has_no_write_methods(client, method):
    assert client("/api/home", method=method)[0].status == 501


def test_pages_forbid_inline_script_and_cross_origin_reads(client):
    reply, body = client("/memory", key=False)
    assert reply.status == 200 and b"/static/app.js" in body
    policy = reply.getheader("Content-Security-Policy")
    assert "script-src 'self'" in policy and "unsafe" not in policy
    assert reply.getheader("Access-Control-Allow-Origin") is None


@pytest.mark.parametrize("path", ["/static/../auth.py", "/static/%2e%2e/auth.py", "/static//etc/passwd"])
def test_static_files_cannot_escape_their_folder(client, path):
    assert client(path)[0].status == 404


def test_ticket_is_short_lived_and_signed(client):
    key = auth.load_key(create=True)
    ticket = auth.make_ticket(key, client.instance)
    reply, body = client("/api/session", key=False, X_Agam_Ticket=ticket)
    assert reply.status == 200
    assert auth.check_token(key, json.loads(body)["token"])
    old = auth.make_ticket(key, client.instance, time.time() - auth.TICKET_SECONDS - 5)
    for bad in (old, ticket[:-1] + "x", "", "\u00b2.x".encode().decode("latin-1")):
        assert client("/api/session", key=False, X_Agam_Ticket=bad)[0].status == 401


def test_simultaneous_sign_ins_have_distinct_codes(client):
    key = auth.load_key(create=True)
    now = time.time()
    codes = [auth.make_ticket(key, client.instance, now) for _ in range(2)]
    for code in codes:
        assert client("/api/session", key=False, X_Agam_Ticket=code)[0].status == 200
        assert client("/api/session", key=False, X_Agam_Ticket=code)[0].status == 401


def test_expired_browser_session_requires_pairing_again(client, monkeypatch):
    key = auth.load_key(create=True)
    old = auth.session_token(key)
    later = time.time() + auth.SESSION_SECONDS + 1
    monkeypatch.setattr(time, "time", lambda: later)
    assert client("/api/home", key=False, Authorization=f"Bearer {old}")[0].status == 401
    assert client("/api/home")[0].status == 200


def test_key_is_private_and_inside_the_guarded_folder(home):
    auth.load_key(create=True)
    path = auth.key_path()
    assert path.parent == home / ".agam" / "knowledge" / "sealed"
    assert path.stat().st_mode & 0o777 == 0o600


def test_codex_guard_denies_the_key(home):
    from agam.hooks import scope_guard

    environment = {"AGAM_DATA_HOME": str(home / ".agam")}
    scopes = home / ".agam" / "knowledge" / "scopes"
    scopes.mkdir()
    (scopes / "registry.json").write_text(
        json.dumps({"schema_version": 1, "vaults": [], "agents": {"codex": []}})
    )
    decision = scope_guard.evaluate_hook(
        {"tool_name": "Bash", "tool_input": {"command": f"cat {auth.key_path()}"}, "cwd": str(home)},
        restricted_roots=scope_guard._configured_roots(environment),
        home=home,
    )
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_memory_search_treats_wildcards_as_text(home):
    assert [item["name"] for item in data.memory({"q": "100%"})["items"]] == ["use-wal"]
    assert data.memory({"q": "_____"})["total"] == 0
    assert data.memory({"type": "project"})["total"] == 1


def test_memory_item_shows_source_state_and_links(home):
    item = data.memory_item({"id": "1"})
    assert item["agent"] == "Codex" and item["retired"]
    assert item["properties"] == [{"key": "severity", "value": "high"}]
    assert item["links"] == [
        {"relation": "learned_in", "outgoing": True, "id": 2, "name": "agam", "type": "project"}
    ]
    assert data.memory_item({"id": "2"})["updated"] == 1767225600
    assert data.memory_item({"id": "9"}) is None
    assert data.memory_item({"id": "1 OR 1=1"}) is None


def test_reading_never_changes_the_graph(home):
    graph = home / ".agam" / "knowledge" / "graph.db"
    before = graph.read_bytes()
    for reader in data.READERS.values():
        reader({"id": "1"})
    assert graph.read_bytes() == before


def test_missing_graph_is_reported_and_not_created(client, home):
    graph = home / ".agam" / "knowledge" / "graph.db"
    graph.unlink()
    reply, body = client("/api/memory")
    assert reply.status == 503 and json.loads(body) == {"error": "graph_missing"}
    assert client("/api/home")[0].status == 200
    assert not graph.exists()


def test_sessions_read_queue_failures_and_both_log_headers(home):
    root = home / ".agam"
    for folder, name in (("queue", "a"), ("queue-errors", "b")):
        (root / folder).mkdir()
        (root / folder / f"{name}.json").write_text(
            json.dumps({"session_id": name, "agent": "claude", "cwd": "/x/shop", "ts": 1767225600})
        )
    (root / "queue" / "broken.json").write_text("{")
    (root / "work-log.md").write_text(
        "# Work Log\n\n---\n\n## 2026-01-02 | shop | 09:10\n\nFirst.\n\n### 11:20 | shop (continued)\n\nSecond.\n"
    )
    result = data.sessions({})
    assert result["failed"][0]["agent"] == "Claude Code"
    assert {item["id"] for item in result["waiting"]} == {"a", "broken"}
    assert [(e["day"], e["time"], e["text"]) for e in result["log"]] == [
        ("2026-01-02", "11:20", "Second."),
        ("2026-01-02", "09:10", "First."),
    ]


def test_vault_access_matches_the_registry(home):
    from agam.vault_registry import initialize_registry

    scopes = home / ".agam" / "knowledge" / "scopes"
    scopes.mkdir()
    initialize_registry(scopes / "registry.json", guidance_name="Craft", solutions_name="Fixes")
    result = data.vaults({})
    assert [vault["name"] for vault in result["vaults"]] == ["Craft", "Fixes"]
    assert not result["published"]
    assert result["vaults"][0]["readable"] is False
    assert result["vaults"][0]["entities"] is None


def test_launchd_job_runs_without_the_checkout(home):
    path = service.install(home, "mac")
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] == service.LABEL and job["RunAtLoad"] and job["KeepAlive"]
    library = Path(job["EnvironmentVariables"]["PYTHONPATH"])
    assert library.is_relative_to(home / ".agam")
    # -S hides site-packages: the service must need only the standard library.
    probe = subprocess.run(
        [sys.executable, "-S", "-c", "import agam.web.server, agam.vaults, agam.review_queue, agam.linux_watchdog; print(agam.__file__)"],
        env={"PYTHONPATH": str(library)}, cwd=home, capture_output=True, text=True, timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip().startswith(str(home))
    assert service.install(home, "mac") == path  # safe to repeat


def test_systemd_unit_quotes_paths(home):
    path = service.install(home / "a b%c", "linux")
    text = path.read_text()
    assert f'"HOME={home}/a b%%c"' in text
    assert "WantedBy=default.target" in text


def test_unmanaged_unit_is_not_replaced(home):
    path = service.unit_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\n")
    with pytest.raises(OSError):
        service.install(home, "linux")
    assert path.read_text() == "[Service]\n"


@pytest.mark.parametrize("symlink", [False, True])
def test_foreign_launchd_job_is_not_changed_or_removed(home, symlink):
    plist = service.plist_path(home)
    plist.parent.mkdir(parents=True)
    if symlink:
        plist.symlink_to(home / "foreign.plist")
    original = plistlib.dumps({"Label": "org.example.other"})
    plist.write_bytes(original)
    with pytest.raises(OSError):
        service.install(home, "mac")
    service.uninstall(home)
    assert plist.read_bytes() == original
    assert plist.is_symlink() == symlink


def test_staged_home_never_controls_real_services(home, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("touched the host"))
    service.install(home, "mac")
    service.install(home, "linux")
    with pytest.raises(OSError, match="staged home"):
        service.enable(home)
    service.uninstall(home)
    assert not service.installed(home)


def test_busy_port_stops_with_a_reason(home, monkeypatch, capsys):
    holder = server.Server(("127.0.0.1", 0), server.Handler)
    monkeypatch.setenv("AGAM_UI_PORT", str(holder.server_address[1]))
    assert server.main() == 1
    assert "cannot use port" in capsys.readouterr().err
    holder.server_close()


def test_graph_keeps_the_most_connected_and_the_chosen_memory(home, monkeypatch):
    with sqlite3.connect(home / ".agam" / "knowledge" / "graph.db") as graph:
        graph.executemany(
            "INSERT INTO entities(id,name,type,description,created,updated) VALUES(?,?,'lesson','','x','x')",
            [(number, f"m{number}") for number in range(3, 7)],
        )
        graph.executemany(
            "INSERT INTO relationships(source_id,target_id,relation,created) VALUES(?,?,?,'x')",
            [(3, 2, "a"), (2, 3, "b"), (4, 2, "a"), (5, 5, "self")],
        )
    graph.close()
    result = data.graph({})
    assert result["total"] == 4  # 5 links only to itself and 6 to nothing
    assert [node["id"] for node in result["nodes"]] == [1, 2, 3, 4]
    assert result["edges"] == [(1, 2), (2, 3), (2, 4)]
    monkeypatch.setattr(data, "GRAPH_NODES", 2)
    assert [node["id"] for node in data.graph({"item": "4"})["nodes"]] == [2, 4]


def test_ui_stays_light():
    files = [path for path in server.STATIC.rglob("*") if path.suffix in server.TYPES]
    assert sum(path.stat().st_size for path in files) < 100_000
    assert not any(b"http://" in path.read_bytes().replace(b"http://www.w3.org/", b"") or b"https://" in path.read_bytes() for path in files if path.suffix != ".woff2")


def test_ui_command_opens_only_the_http_address(client, home, monkeypatch, capsys):
    import webbrowser

    from agam import cli

    monkeypatch.setenv("AGAM_UI_PORT", str(client.port))
    monkeypatch.setenv("AGAM_DATA_HOME", "/elsewhere")  # the service ignores this
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    auth.load_key(create=True)
    files = set(home.rglob("*"))
    addresses = []

    def browser(address):
        assert set(home.rglob("*")) == files
        addresses.append(address)
        return True

    monkeypatch.setattr(webbrowser, "open", browser)
    assert cli.main(["ui"]) == 0
    assert addresses == [f"http://127.0.0.1:{client.port}"]
    code = capsys.readouterr().out.strip().splitlines()[-1]
    reply, body = client("/api/session", key=False, X_Agam_Ticket=code)
    assert reply.status == 200
    token = json.loads(body)["token"]
    assert client("/api/health", key=False, Authorization=f"Bearer {token}")[0].status == 200
    assert client("/api/session", key=False, X_Agam_Ticket=code)[0].status == 401


def test_ui_code_cannot_be_replayed_after_restart(home, monkeypatch, capsys):
    import webbrowser
    from agam import cli

    with running_client() as first:
        monkeypatch.setenv("AGAM_UI_PORT", str(first.port))
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(webbrowser, "open", lambda address: True)
        assert cli.main(["ui"]) == 0
        code = capsys.readouterr().out.strip().splitlines()[-1]
        assert first("/api/session", key=False, X_Agam_Ticket=code)[0].status == 200
    with running_client() as second:
        assert second("/api/session", key=False, X_Agam_Ticket=code)[0].status == 401


def test_ui_command_never_stages_credentials_or_signs_in_from_a_pipe(client, home, monkeypatch, capsys):
    import webbrowser

    from agam import cli

    monkeypatch.setenv("AGAM_UI_PORT", str(client.port))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(webbrowser, "open", lambda _: pytest.fail("unexpected launch"))
    assert cli.main(["ui"]) == 1
    out, err = capsys.readouterr()
    assert not out and "terminal" in err
    assert not auth.key_path().exists()


def test_scoped_cli_cannot_issue_a_browser_credential(client, monkeypatch, capsys):
    import webbrowser
    from agam import cli

    monkeypatch.setenv("AGAM_UI_PORT", str(client.port))
    monkeypatch.setenv("AGAM_RECALL_AGENT", "codex")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(webbrowser, "open", lambda _: pytest.fail("scoped launch"))
    assert cli.main(["ui"]) == 1
    assert not auth.key_path().exists()
    assert "scoped recall" in capsys.readouterr().err


def test_ui_command_reports_a_stopped_service(home, monkeypatch, capsys):
    from agam import cli

    with server.Server(("127.0.0.1", 0), server.Handler) as unused:
        monkeypatch.setenv("AGAM_UI_PORT", str(unused.server_address[1]))
    assert cli.main(["ui"]) == 1
    assert "nothing answers" in capsys.readouterr().err


def test_last_sync_ignores_runs_without_an_agent(home):
    logs = home / ".agam" / "logs"
    logs.mkdir()
    log = logs / "watchdog.log"
    log.write_text(
        "[2026-01-01T00:00:00Z] drain-done ok=1 err=0 retry=0\n"
        "[2026-01-01T00:05:00Z] no-invoker queue-depth=5\n"
    )
    assert data.health({})["sync"] == {
        "running": True, "fix": "", "last_run": 1767225600, "blocked": True,
    }
    with log.open("a") as stream:
        stream.write("[2026-01-01T00:10:00Z] queue-empty invoker=host\n")
    assert data.health({})["sync"]["blocked"] is False


def test_agent_is_connected_only_when_every_hook_is_registered(home):
    from agam.agents.claude import ClaudeAgent

    ClaudeAgent().install(home)
    state = lambda: {a["name"]: a["connected"] for a in data.health({})["agents"]}  # noqa: E731
    assert state() == {"Claude Code": True, "Cursor": False, "Codex": False}
    settings = home / ".claude" / "settings.json"
    content = json.loads(settings.read_text())
    del content["hooks"]["Stop"]
    settings.write_text(json.dumps(content))
    assert state()["Claude Code"] is False


def test_damaged_graph_still_leaves_home_and_health_readable(client, home):
    graph = home / ".agam" / "knowledge" / "graph.db"
    raw = bytearray(graph.read_bytes())
    raw[4096:] = b"\xff" * (len(raw) - 4096)
    graph.write_bytes(raw)
    for name in ("home", "health"):
        assert client(f"/api/{name}")[0].status == 200
    assert data.health({})["memory"]["state"] == "graph_unreadable"
    reply, body = client("/api/memory")
    assert reply.status == 503 and json.loads(body) == {"error": "graph_unreadable"}


def test_memory_list_can_keep_its_expanded_length(home, monkeypatch):
    monkeypatch.setattr(data, "PAGE_SIZE", 1)
    assert len(data.memory({})["items"]) == 1
    assert len(data.memory({"limit": "2"})["items"]) == 2


def test_reviews_are_found_without_a_pointer(home, monkeypatch):
    from agam.review_queue import ReviewQueue

    scopes = home / ".agam" / "knowledge" / "scopes"
    scopes.mkdir()
    assert data._read_reviews() == []
    (scopes / "active.json").write_text("{}")
    assert data._read_reviews() == []
    called = []
    monkeypatch.setattr(ReviewQueue, "discover", classmethod(lambda cls, root: called.append(root) or (_ for _ in ()).throw(OSError())))
    with pytest.raises(data.Unavailable):
        data._read_reviews()
    assert called


@pytest.mark.parametrize("reason", [
    "active_manifest_unavailable", "review_provenance_unavailable", "sealed_review_run_unavailable",
])
def test_absent_review_run_is_empty_only_without_a_pointer(home, monkeypatch, reason):
    from agam.review_queue import ReviewQueue, ReviewQueueError

    def unavailable(cls, root):
        raise ReviewQueueError(reason)

    knowledge = home / ".agam" / "knowledge"
    (knowledge / "scopes").mkdir()
    (knowledge / "scopes/active.json").write_text("{}")
    monkeypatch.setattr(ReviewQueue, "discover", classmethod(unavailable))
    assert data.home({})["reviews"] == 0
    assert data.vaults({})["reviews_readable"]
    (knowledge / "sealed").mkdir()
    (knowledge / "sealed/review-active.json").write_text("{}")
    with pytest.raises(data.Unavailable):
        data._read_reviews()


def test_service_ignores_python_files_in_the_home_folder(home):
    command = plistlib.loads(service.install(home, "mac").read_bytes())
    (home / "queue.py").write_text("raise SystemExit('shadowed')")
    monkey = [*command["ProgramArguments"][:-2], "-c", "import queue; print(queue.__file__)"]
    result = subprocess.run(monkey, cwd=home, env=command["EnvironmentVariables"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and str(home) not in result.stdout


def test_ui_failure_does_not_stop_the_install(home, monkeypatch, capsys):
    from agam import installer

    monkeypatch.setattr(service, "install", lambda *_: (_ for _ in ()).throw(OSError("no space")))
    answers = {"name": "a", "primary-goal": "b", "projects-dir": "c", "platform": "mac", "container-mode": "none", "bootstrap-now": False}
    result = installer.run_install(answers, targets=["claude"], home=home, write_plist=True)
    assert result.wrote_plist and not result.wrote_ui
    assert "web UI not installed (no space)" in capsys.readouterr().err
