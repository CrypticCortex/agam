"""Work-item aliases, forked sessions and open questions."""

import json
import sqlite3

import pytest

from agam import conversations
from agam.continuity import context_for
from tests.test_conversation_ingest import ingest, write_jsonl
from tests.test_conversations import capture
from tests.test_view_rebuild import age_view
from tests.test_work_memory import command


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr("agam.history_cli._interactive", lambda: True)


def alias(history, capsys, old, new, *extra, **options):
    return command(history, capsys, "alias", "--work", old, "--to", new, *extra, session="", **options)


def decide(history, capsys, work, text, **options):
    return command(history, capsys, "decision", text, "--work", work, **options)


def works(history, work, **options):
    return {r["text"].splitlines()[1]: r.get("via_alias") for r in
            conversations.search(history[0], agent="codex", work=work, **options) if not r["kind"].startswith("alias")}


def test_successor_reads_its_direct_predecessors(history, capsys, terminal):
    for work in "abc":
        decide(history, capsys, work, f"from {work}")
    one = alias(history, capsys, "A", "b")
    assert alias(history, capsys, "A", "b") == one
    two = alias(history, capsys, "b", "c")
    assert works(history, "B") == {"Decision: from b": None, "Decision: from a": one["event_id"]}
    assert works(history, "c") == {"Decision: from c": None, "Decision: from b": two["event_id"]}
    assert works(history, "a") == {"Decision: from a": None}
    (record,) = [r for r in conversations.search(history[0], agent="codex", work="b") if r["text"].endswith("from a")]
    assert record["work"] == "a"


def test_one_item_can_have_two_successors_and_removal_closes_one(history, capsys, terminal):
    decide(history, capsys, "old", "shared")
    alias(history, capsys, "old", "new1")
    alias(history, capsys, "old", "new2")
    removed = alias(history, capsys, "old", "new1", "--remove")
    assert removed["status"] == "ready"
    assert works(history, "new1") == {}
    assert len(works(history, "new2")) == 1
    alias(history, capsys, "old", "new1")
    assert len(works(history, "new1")) == 1


def test_alias_cycle_ends_and_returns_each_note_once(history, capsys, terminal):
    decide(history, capsys, "a", "from a")
    decide(history, capsys, "b", "from b")
    alias(history, capsys, "a", "b")
    alias(history, capsys, "b", "a")
    for work in "ab":
        records = conversations.search(history[0], agent="codex", work=work)
        assert len({r["event_id"] for r in records}) == len(records) == 4
        assert set(works(history, work)) == {"Decision: from a", "Decision: from b"}


def test_own_notes_come_before_newer_predecessor_notes(history, capsys, terminal):
    alias(history, capsys, "old", "new")
    decide(history, capsys, "new", "mine")
    decide(history, capsys, "old", "later")
    (first,) = conversations.search(history[0], agent="codex", work="new", limit=1)
    assert first["text"].endswith("mine")


def test_alias_stays_within_its_source(history, capsys, terminal, tmp_path):
    root, _, policy = history
    other = tmp_path / "other"
    other.mkdir()
    policy["sources"]["other"] = {"root": str(other), "writers": ["claude"]}
    policy["profiles"]["shared"]["sources"].append("other")
    (root / "config.json").write_text(json.dumps(policy))
    capture(history, cwd=str(other), role="assistant", text="Work item: old\nDecision: elsewhere")
    decide(history, capsys, "old", "here")
    alias(history, capsys, "old", "new")
    assert set(works(history, "new")) == {"Decision: here"}


def test_alias_needs_a_terminal_and_two_valid_items(history, capsys, monkeypatch, terminal):
    for old, new in [("a", "A"), ("a", "../b")]:
        with pytest.raises(SystemExit):
            alias(history, capsys, old, new)
    with pytest.raises(SystemExit):
        command(history, capsys, "alias", "--work", "a", session="")
    monkeypatch.undo()  # Captured output is not a terminal.
    with pytest.raises(SystemExit):
        alias(history, capsys, "a", "b")
    assert not (history[0] / "private").exists()


def test_message_cannot_pose_as_an_alias_or_explicit_note(history, capsys):
    decide(history, capsys, "a", "from a")
    body = "Work item: a\nContinues as: b"
    for turn in ("note:spoof", "note:" + "0" * 64, "observed:spoof"):
        assert capture(history, role="assistant", turn_id=turn, text=body) == {
            "status": "invalid", "reason": "reserved_turn_id"}
    capture(history, role="assistant", turn_id="ordinary", text=body)
    assert works(history, "b") == {}


def test_spoof_stored_before_the_prefix_was_reserved_is_not_trusted_on_rebuild(history, capsys):
    decide(history, capsys, "a", "from a")
    with sqlite3.connect(history[0] / "private/evidence.sqlite") as db:
        db.row_factory = sqlite3.Row
        conversations._record(db, source="agam", agent="claude", session_id="s", turn_id="note:spoof",
                              role="assistant", text="Work item: a\nContinues as: b")
    conversations.rebuild_views(history[0])
    assert works(history, "b") == {}


@pytest.mark.parametrize("turn", ["note:spoof", "observed:spoof"])
def test_import_rejects_reserved_turn_ids(history, tmp_path, turn):
    path = tmp_path / "session.jsonl"
    write_jsonl(path, [{"type": "user", "promptId": turn, "uuid": "u", "message": {"content": "hello"}}])
    result = ingest(history, path)
    assert (result["status"], result["imported"]) == ("incomplete", 0)


def test_withdrawing_the_alias_session_closes_the_alias(history, capsys, terminal):
    decide(history, capsys, "a", "from a")
    command(history, capsys, "alias", "--work", "a", "--to", "b", session="human")
    assert works(history, "b")
    command(history, capsys, "retract", session="human")
    assert works(history, "b") == {}


def test_alias_in_an_older_view_waits_for_a_rebuild(history, capsys, terminal):
    decide(history, capsys, "a", "from a")
    age_view(history)
    assert alias(history, capsys, "a", "b")["rebuild_needed"] is True
    assert works(history, "b") == {}
    conversations.rebuild_views(history[0])
    assert works(history, "b")


# Forks


def talk(history, session, messages, start=0, **options):
    """Turn IDs differ per session: no client documents them as stable across forks."""
    for index, (role, text) in enumerate(messages, start):
        capture(history, session_id=session, turn_id=f"{session}-{index}", role=role, text=text, **options)


SHARED = [("user", "start"), ("assistant", "ready"), ("user", "try blue"), ("assistant", "blue done")]


def visible(history, **options):
    return [(r["session_id"], r["text"]) for r in reversed(conversations.search(history[0], agent="codex", **options))]


def test_fork_shows_the_shared_run_once_and_filters_before_the_limit(history):
    talk(history, "one", SHARED)
    talk(history, "two", [*SHARED, ("user", "try green")])
    assert visible(history) == [("one", text) for _, text in SHARED] + [("two", "try green")]
    assert visible(history, limit=2) == [("one", "blue done"), ("two", "try green")]
    assert set(visible(history, query="blue")) == {("one", "try blue"), ("one", "blue done")}
    with sqlite3.connect(history[0] / "private/evidence.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 9


def test_hidden_copy_is_still_readable_by_event_id(history):
    talk(history, "one", SHARED)
    talk(history, "two", SHARED[:-1])
    event = capture(history, session_id="two", turn_id="two-3", role="assistant", text="blue done")["event_id"]
    assert visible(history, event_id=event) == [("two", "blue done")]


def test_shared_opening_prompt_is_not_a_fork(history):
    talk(history, "one", [("user", "start"), ("assistant", "ready"), ("user", "red")])
    talk(history, "two", [("user", "start"), ("assistant", "ready"), ("user", "green")])
    assert len(visible(history)) == 6


def test_repeats_and_reversions_in_one_session_stay_visible(history):
    talk(history, "one", [("user", "use A"), ("user", "use B"), ("user", "use A"), ("user", "use B"), ("user", "use A")])
    assert [text for _, text in visible(history)] == ["use A", "use B", "use A", "use B", "use A"]


def test_same_run_from_another_agent_or_source_is_not_a_fork(history, tmp_path):
    root, _, policy = history
    other = tmp_path / "other"
    other.mkdir()
    policy["sources"]["other"] = {"root": str(other), "writers": ["claude"]}
    policy["profiles"]["shared"]["sources"].append("other")
    (root / "config.json").write_text(json.dumps(policy))
    talk(history, "one", SHARED)
    talk(history, "two", SHARED, agent="cursor")
    talk(history, "three", SHARED, cwd=str(other))
    assert len(visible(history)) == 12


def test_notes_and_observed_failures_do_not_break_the_run(history, capsys):
    from agam import failures
    talk(history, "one", SHARED[:2])
    decide(history, capsys, "a", "a note between", session="one")
    failures.observe(history[0], agent="claude", session_id="one", turn_id="t", cwd=str(history[1]),
                     command="false", error="Exit code 1")
    talk(history, "one", SHARED[2:], start=2)
    talk(history, "two", SHARED)
    assert not [text for session, text in visible(history) if session == "two"]


def test_revised_original_makes_the_different_copy_visible(history):
    talk(history, "one", SHARED)
    talk(history, "two", SHARED)
    capture(history, session_id="one", turn_id="one-3", role="assistant", text="blue failed")
    assert ("two", "blue done") in visible(history)
    capture(history, session_id="two", turn_id="two-3", role="assistant", text="blue failed")
    assert not [text for session, text in visible(history) if session == "two"]


def test_withdrawing_the_original_does_not_hide_the_fork(history, capsys):
    talk(history, "one", SHARED)
    talk(history, "two", SHARED)
    command(history, capsys, "retract", session="one")
    assert visible(history) == [("two", text) for _, text in SHARED]


@pytest.mark.parametrize("position", [1, 3])
def test_copied_summary_does_not_replace_a_newer_one(history, position):
    old = "Work item: x\nDecision: first"
    messages = list(SHARED)
    messages[position] = ("assistant", old)
    talk(history, "one", messages)
    new = capture(history, session_id="later", role="assistant", text="Work item: x\nDecision: second")["event_id"]
    talk(history, "two", messages)
    (note,) = conversations.search(history[0], agent="codex", work="x")
    assert note["event_id"] == new
    conversations.rebuild_views(history[0])
    assert [r["event_id"] for r in conversations.search(history[0], agent="codex", work="x")] == [new]


def test_copied_summary_never_reopens_a_withdrawn_note(history, capsys):
    messages = [("user", "start"), ("assistant", "Work item: x\nDecision: first"), *SHARED[2:]]
    talk(history, "one", messages)
    capture(history, session_id="later", role="assistant", text="Work item: x\nDecision: second")
    talk(history, "two", messages[:2])
    command(history, capsys, "retract", session="later")
    talk(history, "two", messages[2:], start=2)
    assert not conversations.search(history[0], agent="codex", work="x")


# Open questions


def packet(history, **options):
    options = {"agent": "codex", "session_id": "reader", "cwd": str(history[1]), "work": "ship", **options}
    text = context_for(history[0], **options)
    return text, [json.loads(line) for line in text.splitlines()[1:]]


def handoff(history, capsys, question, work="ship", **options):
    extra = ["--open", question] if question else []
    return command(history, capsys, "handoff", "--work", work, "--state", "built", "--next", "wait", *extra, **options)


def answers(records):
    return [(r["text"], r["possible_answer_to"]) for r in records if "possible_answer_to" in r]


def test_later_match_is_a_possible_answer_until_the_next_handoff(history, capsys):
    capture(history, text="Earlier talk about the launch date.")
    asked = handoff(history, capsys, "which launch date?")["event_id"]
    capture(history, turn_id="t2", text="The launch date is Friday.")
    capture(history, turn_id="t3", text="Unrelated lunch plans.")
    text, records = packet(history)
    assert answers(records) == [("The launch date is Friday.", asked)]
    assert "which launch date?" in text
    handoff(history, capsys, "")
    assert answers(packet(history)[1]) == []


@pytest.mark.parametrize("question", ["none", "NONE", "???"])
def test_no_question_means_no_answers(history, capsys, question):
    handoff(history, capsys, question)
    capture(history, text="none of this matters")
    assert answers(packet(history)[1]) == []


def test_possible_answers_keep_the_byte_budget_and_the_source(history, capsys, tmp_path):
    root, _, policy = history
    other = tmp_path / "other"
    other.mkdir()
    policy["sources"]["other"] = {"root": str(other), "writers": ["claude"]}
    policy["profiles"]["shared"]["sources"].append("other")
    (root / "config.json").write_text(json.dumps(policy))
    handoff(history, capsys, "launch date")
    capture(history, cwd=str(other), text="The launch date elsewhere.")
    capture(history, turn_id="big", text="launch date " + "word " * 3000)
    text, records = packet(history, limit_bytes=2000)
    assert len(text.encode()) <= 2000
    assert "elsewhere" not in text
    assert [r.get("note", "")[:12] for r in records if "possible_answer_to" in r] == ["text omitted"]


def test_successor_handoff_closes_the_predecessor_question(history, capsys, terminal):
    handoff(history, capsys, "launch date", work="old")
    alias(history, capsys, "old", "ship")
    capture(history, text="The launch date is Friday.")
    assert len(answers(packet(history)[1])) == 1
    assert any("via_alias" in r for r in packet(history)[1])
    handoff(history, capsys, "")
    assert answers(packet(history)[1]) == []


def test_prompt_that_names_an_item_gets_its_notes_and_answers(history, capsys, terminal):
    old = decide(history, capsys, "PR-41", "keep the old parser")["event_id"]
    asked = handoff(history, capsys, "which launch date?", work="PR-42")["event_id"]
    joined = alias(history, capsys, "PR-41", "PR-42")["event_id"]
    capture(history, turn_id="t2", text="The launch date is Friday.")
    for number in range(8):
        capture(history, turn_id=f"later-{number}", text=f"Unrelated chatter {number}.")

    _, records = packet(history, work="", prompt="Please continue pr-42.")

    found = {record["event_id"]: record for record in records}
    assert answers(records) == [("The launch date is Friday.", asked)]
    assert found[old]["via_alias"] == joined
    _, records = packet(history, work="", prompt="Please continue PR-421.")
    assert not {old, asked} & {record["event_id"] for record in records if record.get("via_alias")}
    assert answers(records) == []


def test_ordinary_word_does_not_select_a_work_item(history, capsys):
    handoff(history, capsys, "which launch date?", work="ship")
    capture(history, turn_id="t2", text="The launch date is Friday.")
    assert answers(packet(history, work="", prompt="ship it")[1]) == []


def test_named_item_of_an_unreadable_source_stays_hidden(history, capsys):
    from agam import conversations as store, history_view
    handoff(history, capsys, "", work="PR-42")
    with history_view.reader(history[0], "codex", store.load_policy(history[0])) as view:
        assert view.named_work("PR-42", project="agam") == "pr-42"
        assert view.named_work("PR-42", project="private") == ""
