import io
import os

import pytest

from agam.hooks import graph_recall
from tests.test_graph_recall import (
    _select_guidance_store_for_module,
    scoped_graph_env as scoped_graph_env,
)


def test_verified_snapshot_is_read_once_within_one_invocation(kg_env, monkeypatch):
    env, _, _ = kg_env
    _, store = _select_guidance_store_for_module(env, monkeypatch)
    monkeypatch.setattr(graph_recall, "_VERIFIED_BYTES", {})
    read = os.read
    reads = []
    def counted(fd, size):
        metadata = os.fstat(fd)
        if (metadata.st_dev, metadata.st_ino) == store.identity:
            reads.append(size)
        return read(fd, size)
    monkeypatch.setattr(os, "read", counted)
    first = graph_recall._connect_db()
    first.close()
    observed = len(reads)
    assert observed > 0
    second = graph_recall._connect_db()
    second.close()
    assert len(reads) == observed


def test_snapshot_cache_is_discarded_even_when_invocation_fails(monkeypatch):
    monkeypatch.setattr(graph_recall, "_recall_agent", lambda: "codex")
    monkeypatch.setattr(graph_recall, "cleanup_stale_tmp", lambda: None)
    monkeypatch.setattr(graph_recall.sys, "stdin", io.StringIO('{"prompt":"Agam","session_id":"s"}'))
    def fail(*args):
        raise RuntimeError("synthetic failure")
    monkeypatch.setattr(graph_recall, "_main_codex", fail)
    with pytest.raises(RuntimeError):
        graph_recall.main()
    assert graph_recall._VERIFIED_BYTES is None
