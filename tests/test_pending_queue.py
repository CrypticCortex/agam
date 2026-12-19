import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agam.tools import pending_queue as queue


def enqueue(root, **changes):
    values = dict(session_id="same/session", agent="claude", transcript_path="/source", cwd="/project", context="host")
    values.update(changes)
    return queue.enqueue_file(root, **values)


def test_agent_and_untruncated_session_identity_do_not_collide(tmp_path):
    paths = [enqueue(tmp_path), enqueue(tmp_path, agent="cursor"), enqueue(tmp_path, session_id="same_session"), enqueue(tmp_path, session_id="x" * 100 + "a"), enqueue(tmp_path, session_id="x" * 100 + "b")]
    assert len(set(paths)) == 5


def test_concurrent_generations_keep_greatest_committed_watermark(tmp_path):
    with ThreadPoolExecutor(max_workers=6) as workers:
        paths = list(workers.map(lambda seq: enqueue(tmp_path, captured_through=seq), range(30)))
    assert len(set(paths)) == 1
    assert json.loads(paths[0].read_text())["captured_through"] == 29
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_symlinked_ancestor_above_the_queue_is_accepted(tmp_path):
    (tmp_path / "realhome" / ".agam").mkdir(parents=True)
    (tmp_path / "home").symlink_to(tmp_path / "realhome", target_is_directory=True)
    target = enqueue(tmp_path / "home" / ".agam" / "queue")
    assert json.loads(target.read_text())["session_id"] == "same/session"
    assert (tmp_path / "realhome" / ".agam" / "queue" / target.name).is_file()


def test_symlinked_queue_directory_is_still_rejected(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "queue").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError, match="unsafe_queue_directory"):
        enqueue(tmp_path / "queue")
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("existing", ["", "[]", "not json", '{"captured_through": "x"}'])
def test_unreadable_existing_entry_is_overwritten(tmp_path, existing):
    target = enqueue(tmp_path)
    target.write_text(existing)
    assert enqueue(tmp_path, transcript_path="/second") == target
    assert json.loads(target.read_text())["transcript_path"] == "/second"
    assert not list(tmp_path.glob("*.tmp"))
