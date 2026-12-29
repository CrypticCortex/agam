"""Shared pytest fixtures.

Test-isolation safety net: strip every agam env var before each test so a test
can never read from or write to a real ~/.claude or ~/.agam via the ambient
environment. Tests that need these set provide their own via monkeypatch or by
passing explicit paths. This guards against the failure mode where a function
that defaults to a real graph path silently mutates the user's knowledge graph
during a test run.
"""

import json
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_agam_env(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("AGAM_") and key != "AGAM_OSS_LIVE":
            monkeypatch.delenv(key)


@pytest.fixture
def guard_claude_files():
    """Check for writes even when a standalone hook test fails before its assertions."""
    root = Path.home() / ".claude"
    files = (
        "knowledge/graph.db", "knowledge/entity-names.txt", "knowledge/vault-stale.marker",
        "agam/AGAM.md", "agam/.pending-closes.jsonl", "work-log.md",
    )

    def snapshot():
        state = {}
        for name in files:
            try:
                st = (root / name).stat()
                state[name] = st.st_mtime_ns, st.st_size
            except FileNotFoundError:
                pass
        return state

    before = snapshot()
    yield
    assert snapshot() == before, f"Files changed under {root}"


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
