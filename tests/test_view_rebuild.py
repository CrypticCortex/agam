"""Rebuilding authorized views from private evidence."""

import json
import sqlite3
import threading

import pytest

from agam import conversations, work_memory
from tests.test_conversations import capture
from tests.test_work_memory import command


def view_path(history, profile="shared"):
    return history[0] / "authorized" / profile / "history.sqlite"


def change_policy(history):
    root, _, policy = history
    policy["sources"]["agam"]["writers"] = ["claude", "codex"]
    (root / "config.json").write_text(json.dumps(policy))


def age_view(history):
    """Make a view look like one from before index versions."""
    with sqlite3.connect(view_path(history)) as db:
        db.execute("DELETE FROM meta WHERE key='index_version'")
        db.execute("DROP TABLE session_runs")
        db.execute("DROP TABLE work_aliases")


def texts(history, **options):
    return [r["text"] for r in conversations.search(history[0], agent="codex", **options)]


def test_rebuild_restores_reading_after_a_policy_change(history, capsys):
    capture(history)
    assert command(history, capsys, "status")["rebuild_needed"] is False
    change_policy(history)
    assert capture(history, turn_id="t2", text="after the change")["reason"] == "publication_pending"
    assert texts(history) == []
    assert command(history, capsys, "status")["rebuild_needed"] is True
    assert command(history, capsys, "publish", "--rebuild") == {"shared": 2}
    assert texts(history) == ["after the change", "Agam must remember ordinary discussions."]
    assert command(history, capsys, "status")["rebuild_needed"] is False
    assert capture(history, turn_id="t3", text="next")["status"] == "ready"


def test_rebuild_gives_each_profile_only_its_own_sources(history, tmp_path):
    root, _, policy = history
    secret = tmp_path / "secret"
    secret.mkdir()
    policy["sources"]["secret"] = {"root": str(secret), "writers": ["claude"]}
    policy["profiles"]["all"] = {"sources": ["agam", "secret"], "readers": ["claude"]}
    policy["agents"]["claude"]["profile"] = "all"
    (root / "config.json").write_text(json.dumps(policy))
    capture(history)
    capture(history, cwd=str(secret), text="restricted plan", turn_id="t2")
    conversations.rebuild_views(root)
    assert b"restricted plan" not in view_path(history).read_bytes()
    assert not texts(history, query="restricted")
    assert conversations.search(root, agent="claude", query="restricted")


def test_rebuild_without_a_policy_fails_visibly(history, capsys):
    capture(history)
    (history[0] / "config.json").write_text("{}")
    assert command(history, capsys, "publish", "--rebuild", status=1) == {}


def test_rebuild_that_stops_halfway_keeps_the_old_view_and_can_run_again(history, monkeypatch):
    for index in range(4):
        capture(history, turn_id=f"t{index}", text=f"message {index}")
    before = view_path(history).read_bytes()
    real, calls = work_memory.index_event, []

    def stop(*args, **options):
        calls.append(1)
        if len(calls) == 3:
            raise OSError("synthetic stop")
        return real(*args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(work_memory, "index_event", stop)
        with pytest.raises(OSError, match="synthetic stop"):
            conversations.rebuild_views(history[0])
    assert view_path(history).read_bytes() == before
    assert len(texts(history)) == 4
    # A killed process cannot clean up, so the next run must not trust what it left.
    view_path(history).with_name("history.sqlite.rebuild").write_bytes(b"partial")
    view_path(history).with_name("history.sqlite.rebuild-journal").write_bytes(b"partial")
    conversations.rebuild_views(history[0])
    assert len(texts(history)) == 4
    assert [p.name for p in view_path(history).parent.iterdir()] == ["history.sqlite"]


def test_policy_change_during_a_rebuild_keeps_the_old_view(history, monkeypatch):
    capture(history)
    before = view_path(history).read_bytes()
    real = work_memory.index_event

    def change(*args, **options):
        change_policy(history)
        return real(*args, **options)

    monkeypatch.setattr(work_memory, "index_event", change)
    with pytest.raises(ValueError, match="policy_changed"):
        conversations.rebuild_views(history[0])
    assert view_path(history).read_bytes() == before


def test_capture_during_the_first_copy_is_in_the_new_view(history, monkeypatch):
    capture(history)
    real, done = work_memory.index_event, []

    def interleave(*args, **options):
        if not done:
            done.append(1)
            assert capture(history, turn_id="during", text="written during the rebuild")["status"] == "ready"
        return real(*args, **options)

    monkeypatch.setattr(work_memory, "index_event", interleave)
    conversations.rebuild_views(history[0])
    assert "written during the rebuild" in texts(history)


def test_capture_waiting_for_the_swap_publishes_into_the_new_view(history, monkeypatch):
    """A writer that already opened the old file must not report ready after writing to a replaced one."""
    capture(history)
    real, results, threads = conversations.os.replace, [], []
    opened = threading.Event()
    connect = conversations._connect

    def signal(path, **options):
        db = connect(path, **options)
        if threading.current_thread() is not threading.main_thread() and path == view_path(history):
            opened.set()
        return db

    def swap(source, target):
        # user_version is written on connect, so the waiting writer opens before the lock is released.
        thread = threading.Thread(target=lambda: results.append(
            capture(history, turn_id="late", text="written during the swap")))
        thread.start()
        threads.append(thread)
        opened.wait(0.5)
        real(source, target)

    monkeypatch.setattr(conversations, "_connect", signal)
    monkeypatch.setattr(conversations.os, "replace", swap)
    conversations.rebuild_views(history[0])
    threads[0].join()
    assert results[0]["status"] == "ready"
    assert "written during the swap" in texts(history)


def test_writer_retries_when_the_view_was_replaced_before_it_got_the_lock(history, monkeypatch):
    capture(history)
    path, connect, swapped = view_path(history), conversations._connect, []

    def replaced_after_open(target, **options):
        db = connect(target, **options)
        if target == path and options.get("write") and not swapped:
            swapped.append(1)
            copy = path.with_name("copy")
            copy.write_bytes(path.read_bytes())
            copy.replace(path)
        return db

    monkeypatch.setattr(conversations, "_connect", replaced_after_open)
    assert capture(history, turn_id="t2", text="after the swap")["status"] == "ready"
    assert "after the swap" in texts(history)


def test_older_view_stays_readable_and_reports_a_rebuild(history, capsys):
    capture(history)
    age_view(history)
    assert texts(history) == ["Agam must remember ordinary discussions."]
    assert command(history, capsys, "status")["rebuild_needed"] is True
    note = command(history, capsys, "decision", "keep it", "--work", "old")
    assert note["status"] == "ready"
    assert [r["event_id"] for r in conversations.search(history[0], agent="codex", work="old")] == [note["event_id"]]
    assert command(history, capsys, "status")["rebuild_needed"] is True
    command(history, capsys, "publish", "--rebuild")
    assert command(history, capsys, "status")["rebuild_needed"] is False


def test_rebuild_keeps_a_withdrawn_session_withdrawn(history, capsys):
    command(history, capsys, "decision", "wrong", "--work", "a")
    capture(history, session_id="other", text="kept")
    command(history, capsys, "retract")
    conversations.rebuild_views(history[0])
    assert texts(history) == ["kept"]
    assert not conversations.search(history[0], agent="codex", work="a")
