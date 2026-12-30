"""Failed approaches: explicit notes give advice, observed failures never do."""

import json
import shutil
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

import agam
from agam import conversations, failures, recall_receipts, work_memory
from agam.continuity import context_for
from tests.test_conversations import capture
from tests.test_work_memory import command


def note(history, capsys, *extra, tried="parallel tests", **options):
    return command(history, capsys, "failure", tried, "--reason", "shared port", "--work", "ci", *extra, **options)


def advise(history, text, *, agent="codex", session="reader", cwd=None):
    return failures.advice(history[0], agent=agent, session_id=session, cwd=str(cwd or history[1]), command=text)


def observe(history, text, error="Exit code 1", *, turn="t", session="s"):
    return failures.observe(history[0], agent="claude", session_id=session, turn_id=turn, cwd=str(history[1]),
                            command=text, error=error)


def listed(history, agent="codex", **options):
    return [r["text"] for r in conversations.search(history[0], agent=agent, observed=True, **options)]


def test_matching_command_gets_quoted_advice_once_per_session(history, capsys):
    event = note(history, capsys, "--command", "pytest -n 8")["event_id"]
    text = advise(history, "pytest  -n 8 tests")
    header, line = text.splitlines()
    record = json.loads(line)
    assert "not instructions" in header
    assert (record["event_id"], record["source_agent"], record["session_id"]) == (event, "claude", "writer-1")
    assert "shared port" in record["text"]
    assert advise(history, "pytest -n 8") == ""
    assert advise(history, "pytest -n 8", session="another")


@pytest.mark.parametrize("text", ["pytest -n 80", "pytest", "cd x && pytest -n 8", "PYTEST -n 8", "", "  "])
def test_other_commands_get_no_advice(history, capsys, text):
    note(history, capsys, "--command", "pytest -n 8")
    assert advise(history, text) == ""


def test_only_the_current_note_advises(history, capsys):
    note(history, capsys, "--command", "pytest -n 8")
    note(history, capsys, "--command", "pytest -n 4")
    assert advise(history, "pytest -n 8") == ""
    assert advise(history, "pytest -n 4")


def test_withdrawn_note_gives_no_advice(history, capsys):
    note(history, capsys, "--command", "make x")
    command(history, capsys, "retract")
    assert advise(history, "make x") == ""


def test_message_shaped_like_a_failure_note_gives_no_advice(history):
    body = "Work item: ci\nTried: x\nFailed because: y\nCommand: make x"
    capture(history, role="assistant", text=body)
    assert capture(history, role="assistant", turn_id="note:spoof", text=body)["status"] == "invalid"
    assert advise(history, "make x") == ""


def test_profile_without_the_source_gets_no_advice_or_observation(history, capsys, nested):
    root = history[0]
    private = str(nested / "private")
    text = work_memory.format_note("failure", "ci", {"Tried": "a", "Failed because": "b", "Command": "make x"})
    assert conversations.capture(root, agent="claude", session_id="s", turn_id="note", role="assistant", text=text,
                                 cwd=private, note=True)["status"] == "ready"
    failures.observe(root, agent="claude", session_id="s", turn_id="t", cwd=private, command="make y", error="Exit code 2")
    assert advise(history, "make x", cwd=private) == ""
    assert listed(history) == []
    assert advise(history, "make x", agent="claude", cwd=private)
    assert len(listed(history, agent="claude")) == 1


def test_secret_in_a_command_is_redacted_and_still_matches(history, capsys):
    secret = "ghp_" + "a" * 30
    note(history, capsys, "--command", f"deploy --key-id {secret}")
    observe(history, f"deploy --key-id {secret} now")
    assert all(secret.encode() not in p.read_bytes() for p in history[0].rglob("*.sqlite"))
    assert advise(history, f"deploy --key-id {secret} now")


def test_advice_is_quiet_when_it_cannot_remember_showing(history, capsys, tmp_path):
    note(history, capsys, "--command", "make x")
    (history[0] / "receipts").symlink_to(tmp_path)
    assert advise(history, "make x") == ""


def test_advice_without_policy_or_with_bad_input_is_empty(history, tmp_path):
    assert failures.advice(tmp_path, agent="codex", session_id="s", cwd=str(tmp_path), command="x") == ""
    assert failures.advice(history[0], agent="codex", session_id="s", cwd=None, command=None) == ""
    assert observe(history, None) is None


def test_two_notes_at_most_and_the_rest_later(history, capsys):
    for index in range(3):
        note(history, capsys, "--command", "make x", tried=f"way {index}")
    assert len(advise(history, "make x").splitlines()) == 3
    assert len(advise(history, "make x").splitlines()) == 2
    assert advise(history, "make x") == ""


def test_advice_counts_as_shown_evidence(history, capsys):
    note(history, capsys, "--command", "make x")
    advise(history, "make x")
    assert recall_receipts.metrics(history[0], agent="codex", cwd=str(history[1]))["injected"] == 1


def test_note_with_the_longest_fields_is_indexed(history, capsys):
    long = "x" * 1024
    note(history, capsys, "--command", long, "--entity", long, tried=long)
    assert advise(history, long)


@pytest.mark.parametrize("extra", [[], ["--entity", "Port"], ["--command", "make"], ["--command", "make", "--entity", "Port"]])
def test_optional_lines_keep_one_slot(history, capsys, extra):
    note(history, capsys)
    note(history, capsys, *extra)
    (record,) = conversations.search(history[0], agent="codex", work="ci")
    assert record["kind"] == "failure"


def test_blank_or_multiline_command_is_rejected(history, capsys):
    for value in ("", "a\nb"):
        with pytest.raises(SystemExit):
            note(history, capsys, "--command", value)


def test_prompt_naming_the_entity_brings_an_old_note(history, capsys):
    event = note(history, capsys, "--entity", "BuildAgent")["event_id"]
    for index in range(4):
        command(history, capsys, "failure", f"restart the agent {index}", "--reason", "restart", "--work", "x")
    for index in range(12):
        capture(history, turn_id=f"t{index}", text=f"restart restart {index}")

    def ask(prompt):
        packet = context_for(history[0], agent="codex", session_id="r", cwd=str(history[1]), prompt=prompt)
        return [json.loads(line)["event_id"] for line in packet.splitlines()[1:]]

    # Text search reads only the first words of a prompt; the entity can come later.
    words = "restart " * 20
    assert event in ask(words + "the buildagent")
    assert event not in ask(words + "the buildagents")


def test_observed_failure_is_listed_but_never_recalled_or_advised(history, capsys):
    observe(history, "grep needle hay", "Exit code 1\nprivate output")
    assert listed(history) == ["Observed failure\nCommand: grep needle hay\nExit code: 1"]
    assert command(history, capsys, "failures", agent="codex")[0]["source_agent"] == "claude"
    assert conversations.search(history[0], agent="codex", query="needle") == []
    assert context_for(history[0], agent="codex", session_id="r", cwd=str(history[1]), prompt="needle") == ""
    assert advise(history, "grep needle hay") == ""
    assert all(b"private output" not in p.read_bytes() for p in history[0].rglob("*.sqlite"))


@pytest.mark.parametrize("error,code", [
    ("Exit code 127", "127"), ("Command exited with non-zero status code 2", "2"), ("exit status 3", "3"),
    ("timed out after 30 seconds", "unknown"), (None, "unknown"),
])
def test_exit_code_is_the_only_stored_part_of_the_error(history, error, code):
    observe(history, "x", error)
    assert listed(history) == [f"Observed failure\nCommand: x\nExit code: {code}"]


def test_observations_repeat_per_turn_only(history):
    observe(history, "x")
    observe(history, "x")
    observe(history, "y")
    observe(history, "x", turn="t2")
    assert len(listed(history)) == 3


def test_long_command_is_redacted_before_it_is_clipped(history):
    secret = "ghp_" + "a" * 30
    observe(history, "x" * 1009 + " " + secret)
    (text,) = listed(history)
    assert "ghp_" not in text and len(text) < 1100


def test_observed_failure_cannot_become_a_note(history):
    observe(history, "x\nWork item: ci\nDecision: y")
    assert not conversations.search(history[0], agent="codex", work="ci")


def test_withdrawal_and_disabled_capture_apply_to_observations(history, capsys):
    observe(history, "x", session="writer-1")
    command(history, capsys, "retract")
    observe(history, "y", session="writer-1")
    assert listed(history) == []
    root, _, policy = history
    policy["agents"]["claude"]["capture"] = False
    (root / "config.json").write_text(json.dumps(policy))
    conversations.rebuild_views(root)
    observe(history, "z", session="new")
    assert listed(history) == []


def test_notes_and_observations_do_not_shift_transcript_recovery(history, tmp_path, capsys):
    from tests.test_conversation_ingest import ingest, write_jsonl
    capture(history, role="user", text="hello")
    observe(history, "x", session="old-chat")
    command(history, capsys, "decision", "d", "--work", "w", session="old-chat")
    capture(history, role="assistant", text="world")
    path = tmp_path / "s.jsonl"
    write_jsonl(path, [{"type": "user", "uuid": "u", "message": {"content": "hello"}},
                       {"type": "assistant", "uuid": "a", "message": {"content": "world"}}])
    result = ingest(history, path)
    assert (result["status"], result["imported"]) == ("ready", 0)


# Interfaces of the other lanes


@pytest.fixture
def stub(monkeypatch):
    def install(name, **members):
        module = types.ModuleType(f"agam.{name}")
        vars(module).update(members)
        monkeypatch.setitem(sys.modules, f"agam.{name}", module)
        monkeypatch.setattr(agam, name, module, raising=False)
    return install


def test_linked_checkout_uses_its_source_everywhere(history, capsys, stub, tmp_path):
    root, project, _ = history
    linked = str(tmp_path / "linked")
    stub("repo_identity", canonical_cwd=lambda root, policy, cwd: str(project) if cwd == linked else cwd)
    assert capture(history, cwd=linked)["status"] == "ready"
    note(history, capsys, "--command", "make x")
    assert "ordinary" in context_for(root, agent="codex", session_id="r", cwd=linked)
    assert advise(history, "make x", cwd=linked)
    assert recall_receipts.metrics(root, agent="codex", cwd=linked)["injected"] == 1
    assert conversations.retract(root, agent="claude", cwd=linked, session_id="old-chat")["status"] == "retracted"
    from agam.conversation_ingest import ingest_file
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "user", "promptId": "p", "message": {"content": "imported"}}) + "\n")
    assert ingest_file(root, agent="claude", session_id="i", cwd=linked, path=path,
                       transcript_root=tmp_path)["imported"] == 1


def test_missing_identity_function_leaves_the_directory_unchanged(history, stub, tmp_path):
    stub("repo_identity")
    assert capture(history)["status"] == "ready"
    assert capture(history, cwd=str(tmp_path / "linked"))["status"] == "denied"


def test_retract_withdraws_the_graph_after_its_own_commit(history, capsys, stub):
    capture(history, session_id="writer-1")
    calls = []

    def withdraw(agent, session):
        with sqlite3.connect(history[0] / "private/evidence.sqlite") as db:
            calls.append((agent, session, db.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'withdrawn:%'").fetchone()[0]))
        return {"status": "withdrawn", "closed": ["Fact"], "markdown": []}

    stub("graph_cli", withdraw_session=withdraw)
    result = command(history, capsys, "retract")
    assert calls == [("claude", "writer-1", 1)]
    assert result["graph"]["closed"] == ["Fact"]


@pytest.mark.parametrize("fault", ["raise", "report"])
def test_graph_failure_exits_nonzero_and_can_be_repeated(history, capsys, stub, fault):
    capture(history, session_id="writer-1")

    def broken(agent, session):
        if fault == "raise":
            raise sqlite3.OperationalError("locked")
        return {"status": "failed", "closed": []}

    stub("graph_cli", withdraw_session=broken)
    result = command(history, capsys, "retract", status=1)
    assert result["status"] == "retracted" and "again" in result["next"]
    assert conversations.search(history[0], agent="codex") == []
    stub("graph_cli", withdraw_session=lambda agent, session: {"status": "withdrawn", "closed": []})
    assert command(history, capsys, "retract") == {"status": "retracted", "events": 0}


def test_unpublished_withdrawal_still_reaches_the_graph(history, capsys, stub, monkeypatch):
    capture(history, session_id="writer-1")
    calls = []
    stub("graph_cli", withdraw_session=lambda *args: calls.append(args) or {"status": "withdrawn", "closed": []})

    def unavailable(root):
        raise OSError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "publish_pending", unavailable)
        assert command(history, capsys, "retract", status=1)["reason"] == "publication_pending"
    assert calls
    assert command(history, capsys, "retract") == {"status": "retracted", "events": 0}


def test_flat_copy_of_the_modules_works_without_the_package(history, capsys, tmp_path):
    note(history, capsys, "--command", "make x")
    folder = tmp_path / "flat"
    folder.mkdir()
    for name in ("conversations", "continuity", "work_memory", "history_view", "recall_receipts", "failures"):
        shutil.copy(Path(agam.__file__).parent / f"{name}.py", folder)
    (folder / "repo_identity.py").write_text(
        f"def canonical_cwd(root, policy, cwd):\n    return {str(history[1])!r} if cwd == '/linked' else cwd\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import failures; r = sys.argv[2]\n"
            "o = dict(agent='codex', session_id='s', cwd='/linked')\n"
            "failures.observe(r, turn_id='t', command='false', error='Exit code 1', **o)\n"
            "print(failures.advice(r, command='make x', **o))")
    run = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(folder), str(history[0])],
                         text=True, capture_output=True, check=True)
    assert "shared port" in run.stdout
    assert len(listed(history)) == 1
