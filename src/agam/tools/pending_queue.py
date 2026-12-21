"""Atomic per-agent/session queue entries for the existing watchdog."""

import fcntl
import hashlib
import json
import os
import pathlib
import tempfile
import time


def enqueue_file(queue_dir: pathlib.Path, *, session_id: str, transcript_path: str,
                 cwd: str, context: str, agent: str = "unknown", captured_through: int = 0):
    if not isinstance(session_id, str) or not session_id or not isinstance(agent, str):
        raise ValueError("invalid_queue_identity")
    if type(captured_through) is not int or captured_through < 0:
        raise ValueError("invalid_capture_watermark")
    queue_dir = pathlib.Path(queue_dir).absolute()
    # Only the queue directory itself: ancestors (a symlinked home, macOS /tmp)
    # sit above the agam root and are the user's own layout.
    if queue_dir.is_symlink():
        raise OSError("unsafe_queue_directory")
    queue_dir.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(json.dumps([agent, session_id], separators=(",", ":")).encode()).hexdigest()
    target = queue_dir / (identity + ".json")
    descriptor = os.open(queue_dir / ("." + identity + ".lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.is_symlink():
            raise OSError("unsafe_queue_entry")
        # An empty, corrupt or non-object entry counts as absent and is replaced.
        try:
            previous = json.loads(target.read_text())
        except (FileNotFoundError, ValueError):
            previous = {}
        watermark = previous.get("captured_through", 0) if isinstance(previous, dict) else 0
        if type(watermark) is int and watermark > captured_through:
            return target
        entry = {"session_id": session_id, "transcript_path": transcript_path, "cwd": cwd,
                 "context": context, "agent": agent, "ts": time.time(), "captured_through": captured_through}
        temporary_fd, temporary = tempfile.mkstemp(prefix="." + identity + ".", suffix=".tmp", dir=queue_dir)
        with os.fdopen(temporary_fd, "w") as handle:
            json.dump(entry, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        return target
