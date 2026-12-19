import json
from concurrent.futures import ThreadPoolExecutor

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
