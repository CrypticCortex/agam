"""Tests for the ``agam`` CLI entry point.

Every test monkeypatches away the real installer / bootstrap / subprocess
work. The CLI's job is argparse wiring, YAML loading, and a confirm prompt;
none of the heavy lifting below it should ever run in these tests.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import types

import pytest


# ---------------------------------------------------------------------------
# Tiny mock result so CLI can read .paths / .backup without crashing
# ---------------------------------------------------------------------------


@dataclass
class _MockPaths:
    agam: Path = Path("/tmp/agam")
    hooks: Path = Path("/tmp/hooks")
    tools: Path = Path("/tmp/tools")
    knowledge: Path = Path("/tmp/knowledge")
    launch_agents: Path = Path("/tmp/LaunchAgents")


@dataclass
class _MockAnswers:
    """Minimal stand-in for installer.Answers used by CLI auto-chain logic."""
    name: str = "Alice"
    bootstrap_now: bool = False
    projects_dir: str = "/tmp/projects"


@dataclass
class MockResult:
    success: bool = True
    paths: _MockPaths = None  # type: ignore[assignment]
    backup: Path | None = None
    wrote_plist: bool = False
    answers: _MockAnswers = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.paths is None:
            self.paths = _MockPaths()
        if self.answers is None:
            self.answers = _MockAnswers()


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def test_cli_init_dispatches_to_installer(monkeypatch):
    from agam import cli

    called: list[dict] = []

    def fake_run_install(answers, **kw):
        called.append(kw)
        return MockResult()

    monkeypatch.setattr("agam.installer.run_install", fake_run_install)
    # Explicit target keeps detection deterministic across machines.
    rc = cli.main(["init", "--target", "claude"])
    assert called, "run_install was never invoked"
    assert called[0]["targets"] == ["claude"]
    assert rc == 0


def test_cli_init_target_cursor(monkeypatch):
    from agam import cli

    called: list[dict] = []
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )
    rc = cli.main(["init", "--target", "cursor"])
    assert rc == 0
    assert called[0]["targets"] == ["cursor"]


def test_cli_init_target_codex(monkeypatch):
    from agam import cli

    called: list[dict] = []
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )
    rc = cli.main(["init", "--target", "codex"])
    assert rc == 0
    assert called[0]["targets"] == ["codex"]


def test_cli_init_detected_both_prompts_for_explicit_target_choice(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    called: list[dict] = []
    seen_choices: list[str] = []

    class FakeAgent:
        def __init__(self, name: str):
            self.name = name

        def detect_evidence(self, home):
            return f"{self.name} present"

    class FakeChoice:
        def __init__(self, title, value=None, checked=False):
            self.title = title
            self.value = value
            self.checked = checked

    class FakeQuestion:
        def __init__(self, choices):
            seen_choices.extend(c.title for c in choices)

        def ask(self):
            return ["cursor"]

    fake_questionary = types.SimpleNamespace(
        Choice=FakeChoice,
        select=lambda _message, choices: FakeQuestion(choices),
    )

    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, "questionary", fake_questionary)
    monkeypatch.setattr(
        "agam.agents.detect_agents",
        lambda home: [FakeAgent("claude"), FakeAgent("cursor")],
    )
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )

    rc = cli.main(["init"])
    assert rc == 0
    assert called[0]["targets"] == ["cursor"]
    assert seen_choices == [
        "Claude only",
        "Cursor only",
        "Both Claude + Cursor (recommended)",
    ]


def test_cli_init_detected_three_uses_multi_select(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    called: list[dict] = []
    seen_choices: list[tuple[str, bool]] = []

    class FakeAgent:
        def __init__(self, name: str):
            self.name = name

        def detect_evidence(self, home):
            return f"{self.name} present"

    class FakeChoice:
        def __init__(self, title, value=None, checked=False):
            self.title = title
            self.value = value
            self.checked = checked

    class FakeQuestion:
        def __init__(self, choices):
            seen_choices.extend((c.title, c.checked) for c in choices)

        def ask(self):
            return ["claude", "codex"]

    fake_questionary = types.SimpleNamespace(
        Choice=FakeChoice,
        checkbox=lambda _message, choices: FakeQuestion(choices),
    )
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, "questionary", fake_questionary)
    monkeypatch.setattr(
        "agam.agents.detect_agents",
        lambda home: [
            FakeAgent("claude"),
            FakeAgent("cursor"),
            FakeAgent("codex"),
        ],
    )
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )

    rc = cli.main(["init"])
    assert rc == 0
    assert called[0]["targets"] == ["claude", "codex"]
    assert seen_choices == [
        ("Claude", True),
        ("Cursor", True),
        ("Codex", True),
    ]


def test_cli_init_detected_three_empty_selection_cancels(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    called: list[dict] = []

    class FakeAgent:
        def __init__(self, name):
            self.name = name

        def detect_evidence(self, home):
            return "present"

    class FakeChoice:
        def __init__(self, title, value=None, checked=False):
            self.title = title
            self.value = value
            self.checked = checked

    fake_questionary = types.SimpleNamespace(
        Choice=FakeChoice,
        checkbox=lambda *_args, **_kwargs: types.SimpleNamespace(ask=lambda: []),
    )
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, "questionary", fake_questionary)
    monkeypatch.setattr(
        "agam.agents.detect_agents",
        lambda home: [
            FakeAgent("claude"), FakeAgent("cursor"), FakeAgent("codex")
        ],
    )
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )

    assert cli.main(["init"]) == 1
    assert called == []


def test_cli_init_cancelled_target_prompt_aborts(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    called: list[dict] = []

    class FakeAgent:
        def __init__(self, name: str):
            self.name = name

        def detect_evidence(self, home):
            return f"{self.name} present"

    class FakeChoice:
        def __init__(self, title, value=None):
            self.title = title
            self.value = value

    fake_questionary = types.SimpleNamespace(
        Choice=FakeChoice,
        select=lambda *_args, **_kw: types.SimpleNamespace(ask=lambda: None),
    )

    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, "questionary", fake_questionary)
    monkeypatch.setattr(
        "agam.agents.detect_agents",
        lambda home: [FakeAgent("claude"), FakeAgent("cursor")],
    )
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: called.append(kw) or MockResult(),
    )

    rc = cli.main(["init"])
    assert rc == 1
    assert not called


def test_cli_init_with_answers_yaml(monkeypatch, tmp_path):
    from agam import cli

    answers_path = tmp_path / "a.yaml"
    answers_path.write_text(
        "name: Alice\n"
        "primary-goal: ship\n"
        "projects-dir: /tmp\n"
        "platform: mac\n"
        "container-mode: none\n"
        "bootstrap-now: false\n"
        "targets:\n"
        "  - cursor\n"
    )

    captured: list = []
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda answers, **kw: captured.append((answers, kw)) or MockResult(),
    )

    rc = cli.main(["init", "--answers", str(answers_path)])
    assert rc == 0
    answers, kw = captured[0]
    assert answers["name"] == "Alice"
    assert kw["targets"] == ["cursor"]  # honored targets: from YAML


def test_cli_init_chains_bootstrap_when_bootstrap_now_true(monkeypatch, tmp_path):
    """If the wizard captures bootstrap_now=True, init must auto-invoke
    the bootstrap command."""
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    answers = _MockAnswers(name="Alice", bootstrap_now=True, projects_dir=str(tmp_path))
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda a, **kw: MockResult(answers=answers),
    )

    bootstrap_calls: list[object] = []
    monkeypatch.setattr("agam.cli._cmd_bootstrap", lambda ns: bootstrap_calls.append(ns) or 0)
    monkeypatch.setattr("agam.cli._launchctl_bootstrap", lambda paths: None)

    rc = cli.main(["init", "--target", "claude"])
    assert rc == 0
    assert bootstrap_calls, "bootstrap_now=True must trigger _cmd_bootstrap"
    ns = bootstrap_calls[0]
    assert getattr(ns, "projects") == str(tmp_path)
    assert getattr(ns, "days") == 30
    assert getattr(ns, "yes") is False, "must still show the cost preview to user"


def test_cli_init_does_not_chain_bootstrap_when_bootstrap_now_false(
    monkeypatch, tmp_path
):
    """The default (bootstrap_now=False) must NOT trigger bootstrap."""
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    answers = _MockAnswers(name="Alice", bootstrap_now=False)
    monkeypatch.setattr(
        "agam.installer.run_install",
        lambda a, **kw: MockResult(answers=answers),
    )

    bootstrap_calls: list[object] = []
    monkeypatch.setattr("agam.cli._cmd_bootstrap", lambda ns: bootstrap_calls.append(ns) or 0)
    monkeypatch.setattr("agam.cli._launchctl_bootstrap", lambda paths: None)

    rc = cli.main(["init", "--target", "claude"])
    assert rc == 0
    assert not bootstrap_calls, "bootstrap must NOT fire when user declined"


def test_cli_init_returns_1_on_systemexit(monkeypatch):
    from agam import cli

    def raiser(a, **kw):
        raise SystemExit("refusing to overwrite")

    monkeypatch.setattr("agam.installer.run_install", raiser)

    rc = cli.main(["init", "--target", "claude"])
    assert rc == 1


# ---------------------------------------------------------------------------
# bootstrap
# ---------------------------------------------------------------------------


def _patch_bootstrap_preview(monkeypatch, tmp_path, token_count=1000):
    """Patch scan + token count + estimate so cost preview is non-interactive."""
    from agam.tools import knowledge_graph

    fake_files = [tmp_path / "s1.jsonl"]
    monkeypatch.setattr(knowledge_graph, "DB_PATH", tmp_path / "synthetic-graph.db")
    monkeypatch.setattr(
        "agam.bootstrap.scan_transcripts", lambda *a, **kw: fake_files
    )
    monkeypatch.setattr(
        "agam.bootstrap.count_tokens_in_file", lambda p: token_count
    )
    monkeypatch.setattr("agam.bootstrap.estimate_cost", lambda *a, **kw: 0.001)


def test_cli_bootstrap_dispatches(monkeypatch, tmp_path):
    from agam import cli

    called: list = []

    def fake_run_bootstrap(projects_dir, **kw):
        called.append((projects_dir, kw))
        return {"entities": [{"name": "X"}], "relationships": []}

    monkeypatch.setattr("agam.bootstrap.run_bootstrap", fake_run_bootstrap)
    _patch_bootstrap_preview(monkeypatch, tmp_path)

    rc = cli.main(["bootstrap", "--projects", str(tmp_path), "--yes"])
    assert rc == 0
    assert called, "run_bootstrap was never invoked"
    projects_dir, kw = called[0]
    assert Path(projects_dir) == tmp_path


def test_cli_bootstrap_all_flag_sets_days_none(monkeypatch, tmp_path):
    from agam import cli

    seen_days = []

    def fake_scan(projects_dir, days=30):
        seen_days.append(days)
        return []

    monkeypatch.setattr("agam.bootstrap.scan_transcripts", fake_scan)
    monkeypatch.setattr("agam.bootstrap.count_tokens_in_file", lambda p: 0)
    monkeypatch.setattr("agam.bootstrap.estimate_cost", lambda *a, **kw: 0.0)
    monkeypatch.setattr(
        "agam.bootstrap.run_bootstrap",
        lambda projects_dir, **kw: {"entities": [], "relationships": []},
    )

    rc = cli.main(
        ["bootstrap", "--projects", str(tmp_path), "--all", "--yes"]
    )
    assert rc == 0
    assert seen_days[0] is None


def test_cli_bootstrap_prompts_without_yes(monkeypatch, tmp_path):
    from agam import cli

    inputs = iter(["n"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    _patch_bootstrap_preview(monkeypatch, tmp_path)

    bootstrap_called = []
    monkeypatch.setattr(
        "agam.bootstrap.run_bootstrap",
        lambda *a, **kw: bootstrap_called.append(1)
        or {"entities": [], "relationships": []},
    )

    rc = cli.main(["bootstrap", "--projects", str(tmp_path)])
    assert rc == 1
    assert not bootstrap_called


def test_cli_bootstrap_prompts_with_yes_input(monkeypatch, tmp_path):
    from agam import cli

    inputs = iter(["y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    _patch_bootstrap_preview(monkeypatch, tmp_path)

    bootstrap_called = []
    monkeypatch.setattr(
        "agam.bootstrap.run_bootstrap",
        lambda *a, **kw: bootstrap_called.append(1)
        or {"entities": [], "relationships": []},
    )

    rc = cli.main(["bootstrap", "--projects", str(tmp_path)])
    assert rc == 0
    assert bootstrap_called


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_cli_status_no_crash(monkeypatch, tmp_path, capsys):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("agam.bootstrap._discover_container", lambda: None)

    rc = cli.main(["status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"Agam home:    {tmp_path / '.agam'}" in out
    assert str(tmp_path / ".agam" / "knowledge" / "graph.db") in out
    assert str(tmp_path / ".agam" / "queue") in out
    assert "Codex scoped recall: disabled" in out


def test_cli_status_with_container(monkeypatch, tmp_path, capsys):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "agam.bootstrap._discover_container", lambda: "claude-code-abc"
    )

    rc = cli.main(["status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "claude-code-abc" in out


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_cli_obsolete_sets_status_property(monkeypatch, tmp_path):
    """`agam obsolete <name>` sets status=obsolete and obsoleted-at on the entity."""
    import sqlite3
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))

    # Spin up a fresh KG (using the schema from installer).
    installer.run_install(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        targets=["claude"],
        home=tmp_path,
    )
    kg = tmp_path / ".agam" / "knowledge" / "graph.db"
    conn = sqlite3.connect(str(kg))
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('stale-feature-bug', 'bug', 'Dropped from output schema.', "
        "datetime('now'), datetime('now'))"
    )
    conn.commit()
    conn.close()

    rc = cli.main(["obsolete", "stale-feature-bug", "--reason", "removed entirely"])
    assert rc == 0

    conn = sqlite3.connect(str(kg))
    rows = dict(conn.execute(
        "SELECT p.key, p.value FROM properties p "
        "JOIN entities e ON p.entity_id = e.id "
        "WHERE LOWER(e.name) = 'stale-feature-bug'"
    ).fetchall())
    conn.close()
    assert rows.get("status") == "obsolete"
    assert "obsoleted-at" in rows
    assert rows.get("obsolete-reason") == "removed entirely"


def test_cli_obsolete_missing_entity_returns_1(monkeypatch, tmp_path):
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_install(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        targets=["claude"],
        home=tmp_path,
    )
    rc = cli.main(["obsolete", "nonexistent-entity"])
    assert rc == 1


def test_cli_repair_ok_on_healthy_kg(monkeypatch, tmp_path, capsys):
    """A freshly initialized KG should pass integrity_check + repair clean."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )
    rc = cli.main(["repair"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "integrity_check: OK" in out


def test_cli_digest_runs_on_fresh_install(monkeypatch, tmp_path, capsys):
    """Digest on a fresh install: 0 new entities is a valid state, exit 0."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )
    rc = cli.main(["digest", "--since", "7"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Knowledge graph:" in out


def test_cli_uninstall_dry_run_is_default(monkeypatch, tmp_path, capsys):
    """Default `agam uninstall` (no --confirm) must be a dry run."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )
    rc = cli.main(["uninstall"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "DRY RUN" in out
    # Files must still exist after dry-run.
    assert (tmp_path / ".claude" / "agam" / "AGAM.md").exists()


def test_cli_uninstall_confirm_moves_data_dirs(monkeypatch, tmp_path, capsys):
    """`agam uninstall --confirm` moves agam/ + knowledge/ to .uninstalled-<ts>/."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )
    agam_dir = tmp_path / ".claude" / "agam"
    assert agam_dir.exists()

    rc = cli.main(["uninstall", "--confirm"])
    assert rc == 0
    # Original gone, .uninstalled-<ts>/ sibling appears.
    assert not agam_dir.exists()
    backups = list((tmp_path / ".claude").glob("agam.uninstalled-*"))
    assert len(backups) == 1, f"expected one backup dir, got {backups}"


def test_cli_uninstall_target_cursor_cleans_cursor_only(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    cursor = tmp_path / ".cursor"
    (cursor / "hooks").mkdir(parents=True)
    (cursor / "tools" / "agam").mkdir(parents=True)
    (cursor / "hooks" / "cursor_stop.py").write_text("# agam\n")
    (cursor / "hooks" / "cursor_session_end.py").write_text("# agam\n")
    (cursor / "tools" / "agam" / "pending_queue.py").write_text("# agam\n")
    (cursor / "hooks.json").write_text(
        '{"version":1,"hooks":{"stop":['
        '{"command":"/tmp/cursor_stop.py"},'
        '{"command":"/tmp/keep-me.sh"}'
        ']}}\n'
    )
    (tmp_path / ".agam").mkdir()
    claude_agam = tmp_path / ".claude" / "agam"
    claude_agam.mkdir(parents=True)
    (claude_agam / "AGAM.md").write_text("keep\n")

    rc = cli.main(["uninstall", "--target", "cursor", "--confirm"])
    assert rc == 0
    assert not (cursor / "hooks" / "cursor_stop.py").exists()
    assert not (cursor / "hooks" / "cursor_session_end.py").exists()
    assert not (cursor / "tools" / "agam").exists()
    assert "/tmp/cursor_stop.py" not in (cursor / "hooks.json").read_text()
    assert "/tmp/keep-me.sh" in (cursor / "hooks.json").read_text()
    assert claude_agam.exists()
    assert (tmp_path / ".agam").exists()


def test_cli_uninstall_target_codex_cleans_codex_only(monkeypatch, tmp_path):
    import json
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    codex = tmp_path / ".codex"
    agam_hooks = codex / "hooks" / "agam"
    agam_hooks.mkdir(parents=True)
    (codex / "tools" / "agam").mkdir(parents=True)
    (agam_hooks / "graph_recall.py").write_text("# agam\n")
    (agam_hooks / "codex_stop.py").write_text("# agam\n")
    generic_user_hook = codex / "hooks" / "graph_recall.py"
    generic_user_hook.write_text("# user-owned\n")
    (codex / "hooks.json").write_text(json.dumps({
        "hooks": {
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": str(agam_hooks / "graph_recall.py")}]},
                {"hooks": [{"type": "command", "command": "/tmp/graph_recall.py"}]},
                {"hooks": [{"type": "command", "command": "/tmp/keep-me.sh"}]},
            ],
            "Stop": [
                {"hooks": [{"type": "command", "command": str(agam_hooks / "codex_stop.py")}]},
            ],
        }
    }))
    shared = tmp_path / ".agam"
    shared.mkdir()
    claude_hook = tmp_path / ".claude" / "hooks" / "graph_recall.py"
    claude_hook.parent.mkdir(parents=True)
    claude_hook.write_text("# keep\n")

    rc = cli.main(["uninstall", "--target", "codex", "--confirm"])
    assert rc == 0
    assert not (agam_hooks / "graph_recall.py").exists()
    assert not (agam_hooks / "codex_stop.py").exists()
    assert not (codex / "tools" / "agam").exists()
    cleaned = (codex / "hooks.json").read_text()
    assert str(agam_hooks / "graph_recall.py") not in cleaned
    assert str(agam_hooks / "codex_stop.py") not in cleaned
    assert "/tmp/graph_recall.py" in cleaned
    assert "/tmp/keep-me.sh" in cleaned
    assert generic_user_hook.read_text() == "# user-owned\n"
    assert claude_hook.exists()
    assert shared.exists()


def test_cli_uninstall_claude_cleans_agam_env_vars(monkeypatch, tmp_path):
    import json
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({
        "env": {
            "AGAM_DATA_HOME": "/tmp/agam",
            "AGAM_KG_PATH": "/tmp/graph.db",
            "AGAM_USER_ENTITY": "User",
            "KEEP_ME": "1",
        },
        "hooks": {
            "Stop": [
                {"hooks": [{"command": "/tmp/graph_recall.py"}]},
                {"hooks": [{"command": "/tmp/keep.sh"}]},
            ],
        },
    }))

    rc = cli.main(["uninstall", "--target", "claude", "--confirm"])
    assert rc == 0
    cleaned = json.loads(settings.read_text())
    assert "AGAM_DATA_HOME" not in cleaned["env"]
    assert "AGAM_KG_PATH" not in cleaned["env"]
    assert "AGAM_USER_ENTITY" not in cleaned["env"]
    assert cleaned["env"]["KEEP_ME"] == "1"
    assert "/tmp/keep.sh" in json.dumps(cleaned)
    assert "graph_recall" not in json.dumps(cleaned)


def test_cli_uninstall_both_moves_shared_home_and_cleans_both(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    shared = tmp_path / ".agam"
    shared.mkdir()
    (shared / "AGAM.md").write_text("shared\n")
    claude_hook = tmp_path / ".claude" / "hooks" / "graph_recall.py"
    claude_hook.parent.mkdir(parents=True)
    claude_hook.write_text("# agam\n")
    cursor_hook = tmp_path / ".cursor" / "hooks" / "cursor_stop.py"
    cursor_hook.parent.mkdir(parents=True)
    cursor_hook.write_text("# agam\n")
    cursor_hooks = tmp_path / ".cursor" / "hooks.json"
    cursor_hooks.write_text(
        '{"version":1,"hooks":{"stop":['
        '{"command":"/tmp/cursor_stop.py"},'
        '{"command":"/tmp/keep-me.sh"}'
        ']}}\n'
    )

    rc = cli.main([
        "uninstall",
        "--target",
        "claude",
        "--target",
        "cursor",
        "--confirm",
    ])
    assert rc == 0
    assert not shared.exists()
    assert len(list(tmp_path.glob(".agam.uninstalled-*"))) == 1
    assert not claude_hook.exists()
    assert not cursor_hook.exists()
    assert "/tmp/cursor_stop.py" not in cursor_hooks.read_text()
    assert "/tmp/keep-me.sh" in cursor_hooks.read_text()


def test_cli_uninstall_cancel_does_not_remove_anything(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    claude_hook = tmp_path / ".claude" / "hooks" / "graph_recall.py"
    claude_hook.parent.mkdir(parents=True)
    claude_hook.write_text("# agam\n")
    cursor_hook = tmp_path / ".cursor" / "hooks" / "cursor_stop.py"
    cursor_hook.parent.mkdir(parents=True)
    cursor_hook.write_text("# agam\n")

    class FakeChoice:
        def __init__(self, title, value=None):
            self.title = title
            self.value = value

    fake_questionary = types.SimpleNamespace(
        Choice=FakeChoice,
        select=lambda *_args, **_kw: types.SimpleNamespace(ask=lambda: None),
    )
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, "questionary", fake_questionary)

    rc = cli.main(["uninstall", "--confirm"])
    assert rc == 0
    assert claude_hook.exists()
    assert cursor_hook.exists()


def test_cli_uninstall_shared_home_only_is_not_removed_by_default(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    shared = tmp_path / ".agam"
    shared.mkdir()
    (shared / "AGAM.md").write_text("shared\n")

    rc = cli.main(["uninstall"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing to remove" in out
    assert shared.exists()


def test_cli_uninstall_explicit_target_does_not_remove_orphan_shared_home(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    shared = tmp_path / ".agam"
    shared.mkdir()
    (shared / "AGAM.md").write_text("shared\n")

    rc = cli.main(["uninstall", "--target", "cursor", "--confirm"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing to remove" in out
    assert shared.exists()


def test_cli_uninstall_ignores_non_agam_agent_configs(monkeypatch, tmp_path, capsys):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    claude_settings = tmp_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir()
    claude_settings.write_text('{"hooks":{"Stop":[{"hooks":[]}]}}\n')
    cursor_hooks = tmp_path / ".cursor" / "hooks.json"
    cursor_hooks.parent.mkdir()
    cursor_hooks.write_text(
        '{"version":1,"hooks":{"stop":[{"command":"/tmp/keep-me.sh"}]}}\n'
    )

    rc = cli.main(["uninstall"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing to remove" in out
    assert claude_settings.exists()
    assert cursor_hooks.exists()


def test_cli_upgrade_preserves_identity_and_kg(monkeypatch, tmp_path):
    """`agam upgrade` must not blow away the user's AGAM.md edits or KG data."""
    import sqlite3
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )

    # Simulate user edits to identity + KG.
    agam_md = tmp_path / ".claude" / "agam" / "AGAM.md"
    agam_md.write_text("MY CUSTOM IDENTITY EDIT\n")
    kg = tmp_path / ".claude" / "knowledge" / "graph.db"
    conn = sqlite3.connect(str(kg))
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('my-custom-entity', 'note', 'user-added', datetime('now'), datetime('now'))"
    )
    conn.commit()
    conn.close()

    rc = cli.main(["upgrade"])
    assert rc == 0
    assert agam_md.read_text() == "MY CUSTOM IDENTITY EDIT\n", (
        "upgrade clobbered the user's AGAM.md edits"
    )
    conn = sqlite3.connect(str(kg))
    n = conn.execute(
        "SELECT COUNT(*) FROM entities WHERE name = 'my-custom-entity'"
    ).fetchone()[0]
    conn.close()
    assert n == 1, "upgrade wiped the user's KG entities"


def test_cli_doctor_fails_on_fresh_home(monkeypatch, tmp_path, capsys):
    """Empty HOME -> doctor flags every missing thing, returns 1."""
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("agam.bootstrap._discover_container", lambda: None)

    rc = cli.main(["doctor"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "[FAIL]" in out, "doctor must flag missing identity files on fresh HOME"
    assert "fix:" in out, "doctor must suggest a fix for each failure"
    assert "agam init" in out, "the recommended fix should be agam init"


def test_cli_doctor_passes_after_init(monkeypatch, tmp_path, capsys):
    """After a successful init the critical checks should pass.

    Container + credentials may still WARN (they depend on user env), but
    no FAIL should appear and the exit code should be 0.
    """
    import platform

    if platform.system() != "Darwin":
        pytest.skip("doctor's launchd check is mac-specific; skip elsewhere")

    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("agam.bootstrap._discover_container", lambda: None)

    installer.run_install(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path / "projects"),
            "platform": "mac",
            "container_mode": "none",
            "bootstrap_now": False,
        },
        targets=["claude"],
        home=tmp_path,
    )

    # Stub out launchctl print so the doctor doesn't shell out to the host
    # launchd. Returning rc=0 simulates "plist loaded".
    import subprocess as _sp
    orig_run = _sp.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "launchctl":
            class _R:
                returncode = 0
                stdout = ""
                stderr = ""
            return _R()
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr("subprocess.run", fake_run)

    # Mock the invoker cascade so doctor sees at least one healthy invoker
    # (otherwise it would correctly FAIL on the "no invokers" check; this
    # test is about identity/KG/hooks scaffolding, not invoker health).
    from agam.invoker import HostInvoker, ProbeResult
    monkeypatch.setattr(
        "agam.invoker.probe_all",
        lambda: [(HostInvoker(), ProbeResult(True, "host claude ready", "fast"))],
    )
    monkeypatch.setattr(
        "agam.cli.shutil.which",
        lambda name: "/usr/local/bin/claude" if name == "claude" else None,
    )

    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    # Identity + KG + hooks must pass.
    assert "[FAIL]" not in out, f"doctor should not FAIL on a fresh install:\n{out}"
    assert "All checks passed" in out
    assert rc == 0


def test_cli_doctor_passes_for_codex_only_install(
    monkeypatch, tmp_path, capsys
):
    """Codex-only installs are healthy without ~/.claude or the Claude CLI."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        "agam.cli.shutil.which",
        lambda name: "/opt/codex/bin/codex" if name == "codex" else None,
    )
    monkeypatch.setattr("agam.invoker.probe_all", lambda: [])

    installer.run_install(
        answers={
            "name": "Codex User",
            "primary_goal": "shared agent memory",
            "projects_dir": str(tmp_path / "projects"),
            "platform": "linux",
            "container_mode": "auto",
            "bootstrap_now": False,
        },
        targets=["codex"],
        home=tmp_path,
        write_plist=False,
    )
    monkeypatch.setattr(
        "sqlite3.connect",
        lambda *_args, **_kwargs: pytest.fail(
            "doctor opened the sealed legacy graph in scoped mode"
        ),
    )

    rc = cli.main(["doctor"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "[FAIL]" not in out
    assert "Codex Agam hooks registered" in out
    assert "Codex scoped recall" in out
    assert "disabled" in out
    assert "/hooks" in out
    assert "codex=/opt/codex/bin/codex" in out
    assert "All checks passed" in out


def test_cli_doctor_accepts_codex_from_launchd_absolute_path(
    monkeypatch, tmp_path, capsys
):
    """launchd's persisted Codex path is healthy even when shell PATH differs."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("platform.system", lambda: "Linux")
    codex = tmp_path / "vscode-extension" / "bin" / "codex"
    codex.parent.mkdir(parents=True)
    codex.write_text("#!/bin/sh\nexit 0\n")
    codex.chmod(0o755)

    monkeypatch.setattr(
        "agam.installer.shutil.which",
        lambda name: str(codex) if name == "codex" else None,
    )
    installer.run_install(
        answers={
            "name": "Launchd Codex User",
            "primary_goal": "shared agent memory",
            "projects_dir": str(tmp_path / "projects"),
            "platform": "linux",
            "container_mode": "auto",
            "bootstrap_now": False,
        },
        targets=["codex"],
        home=tmp_path,
        write_plist=True,
    )

    # The interactive shell cannot see Codex, while the installed launchd
    # configuration retains the absolute executable selected during install.
    monkeypatch.setattr("agam.cli.shutil.which", lambda _name: None)
    monkeypatch.setattr("agam.invoker.probe_all", lambda: [])

    rc = cli.main(["doctor"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "[FAIL]" not in out
    assert f"codex={codex.resolve()}" in out
    assert "All checks passed" in out


# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------


def test_cli_reset_dry_run(monkeypatch, tmp_path, capsys):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / ".claude" / ".agam-bootstrap-state.json"
    state.parent.mkdir(parents=True)
    state.write_text("{}")

    rc = cli.main(["reset"])
    assert rc == 0
    assert state.exists(), "reset without --confirm must not remove files"
    out = capsys.readouterr().out.lower()
    assert "would remove" in out or str(state).lower() in out


def test_cli_reset_with_confirm_removes_state(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / ".claude" / ".agam-bootstrap-state.json"
    state.parent.mkdir(parents=True)
    state.write_text("{}")
    candidates = tmp_path / ".claude" / ".agam-bootstrap-candidates.json"
    candidates.write_text("{}")

    rc = cli.main(["reset", "--confirm"])
    assert rc == 0
    assert not state.exists()
    assert not candidates.exists()


def test_cli_reset_preserves_identity_and_kg(monkeypatch, tmp_path):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    agam_dir = tmp_path / ".claude" / "agam"
    agam_dir.mkdir(parents=True)
    identity = agam_dir / "AGAM.md"
    identity.write_text("# Identity")
    kg = tmp_path / ".claude" / "knowledge" / "graph.db"
    kg.parent.mkdir(parents=True)
    kg.write_bytes(b"sqlite")

    rc = cli.main(["reset", "--confirm"])
    assert rc == 0
    assert identity.exists(), "reset must not touch identity files"
    assert kg.exists(), "reset must not touch knowledge graph"


# ---------------------------------------------------------------------------
# unknown
# ---------------------------------------------------------------------------


def test_cli_unknown_command_exits():
    from agam import cli

    with pytest.raises(SystemExit):
        cli.main(["unknown"])


def test_cli_no_args_exits():
    from agam import cli

    # No subcommand at all -- argparse should exit nonzero.
    with pytest.raises(SystemExit):
        cli.main([])


# ---------------------------------------------------------------------------
# Round-trip + recovery tests covering bugs the original suite missed
# ---------------------------------------------------------------------------


def test_cli_obsolete_matches_camelcase_input(monkeypatch, tmp_path):
    """`agam obsolete VoiceFNOL` must match the kebab-case `voice-fnol`
    entity that the normal write path stores. Without input normalization
    the old `LOWER(name) = LOWER(?)` SQL turned "VoiceFNOL" into "voicefnol"
    and missed the actual row -- silent failure for every camelCase input."""
    import sqlite3
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice",
            "primary_goal": "test",
            "projects_dir": str(tmp_path),
            "platform": "linux",
            "container_mode": "auto",
            "bootstrap_now": False,
        },
        home=tmp_path,
    )
    kg = tmp_path / ".claude" / "knowledge" / "graph.db"
    # Mimic the write path: store as kebab-case.
    conn = sqlite3.connect(str(kg))
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('voice-fnol', 'project', 'Voice FNOL.', datetime('now'), datetime('now'))"
    )
    conn.commit()
    conn.close()

    rc = cli.main(["obsolete", "VoiceFNOL", "--reason", "merged"])
    assert rc == 0, "camelCase input must resolve to the kebab-case entity"

    conn = sqlite3.connect(str(kg))
    rows = dict(conn.execute(
        "SELECT p.key, p.value FROM properties p "
        "JOIN entities e ON p.entity_id = e.id WHERE e.name = 'voice-fnol'"
    ).fetchall())
    conn.close()
    assert rows.get("status") == "obsolete"


def test_cli_obsolete_matches_snake_case_input(monkeypatch, tmp_path):
    """snake_case input must also normalize to kebab-case before lookup."""
    import sqlite3
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice", "primary_goal": "test",
            "projects_dir": str(tmp_path), "platform": "linux",
            "container_mode": "auto", "bootstrap_now": False,
        },
        home=tmp_path,
    )
    kg = tmp_path / ".claude" / "knowledge" / "graph.db"
    conn = sqlite3.connect(str(kg))
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('my-feature', 'feature', '', datetime('now'), datetime('now'))"
    )
    conn.commit()
    conn.close()
    rc = cli.main(["obsolete", "my_feature"])
    assert rc == 0


def test_cli_upgrade_keeps_snapshot_on_failure(monkeypatch, tmp_path, capsys):
    """If upgrade raises mid-way, the snapshot directory MUST survive so the
    user can recover. The original finally-block deleted it unconditionally,
    so users following the printed recovery instructions found nothing."""
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice", "primary_goal": "test",
            "projects_dir": str(tmp_path), "platform": "linux",
            "container_mode": "auto", "bootstrap_now": False,
        },
        home=tmp_path,
    )

    def boom(*args, **kwargs):
        raise RuntimeError("simulated upgrade failure mid-install")

    monkeypatch.setattr("agam.installer.run_wizard", boom)

    rc = cli.main(["upgrade"])
    assert rc == 1
    err = capsys.readouterr().err
    # The error message points the user at the snapshot path. Parse it.
    import re
    m = re.search(r"snapshot of your data is at (\S+?)\.\s", err)
    assert m, f"expected snapshot path in stderr, got: {err}"
    snapshot_dir = Path(m.group(1))
    assert snapshot_dir.exists(), (
        f"snapshot was deleted by the finally block: {snapshot_dir}"
    )
    # And it should contain the user's preserved files.
    assert (snapshot_dir / "AGAM.md").exists()


def test_cli_upgrade_cleans_snapshot_on_success(monkeypatch, tmp_path):
    """Happy-path upgrade: snapshot is cleaned up so we don't leak tmp dirs."""
    import re
    import sys as _sys
    from agam import cli, installer

    monkeypatch.setenv("HOME", str(tmp_path))
    installer.run_wizard(
        answers={
            "name": "Alice", "primary_goal": "test",
            "projects_dir": str(tmp_path), "platform": "linux",
            "container_mode": "auto", "bootstrap_now": False,
        },
        home=tmp_path,
    )

    snapshot_seen: list[Path] = []
    orig_mkdtemp = __import__("tempfile").mkdtemp

    def tracked_mkdtemp(*args, **kwargs):
        d = orig_mkdtemp(*args, **kwargs)
        snapshot_seen.append(Path(d))
        return d

    monkeypatch.setattr("tempfile.mkdtemp", tracked_mkdtemp)

    rc = cli.main(["upgrade"])
    assert rc == 0
    assert snapshot_seen, "tempfile.mkdtemp was never called"
    # On success the snapshot MUST be cleaned up.
    for s in snapshot_seen:
        if s.name.startswith(".agam-upgrade-snap-"):
            assert not s.exists(), f"snapshot survived a successful upgrade: {s}"


# ---------------------------------------------------------------------------
# scoped knowledge + selective wiring
# ---------------------------------------------------------------------------


def _write_synthetic_scope_policy(tmp_path: Path) -> Path:
    from agam.vault_registry import initialize_registry

    root = tmp_path / ".agam" / "knowledge" / "scopes"
    root.mkdir(parents=True, exist_ok=True)
    initialize_registry(
        root / "registry.json",
        guidance_name="Craft",
        solutions_name="Repairs",
        agents=("codex",),
    )
    (root / "config.json").write_text(
        json.dumps(
            {
                "agents": {
                    "codex": {
                        "recall": True,
                        "boot-injection": False,
                        "capture": False,
                    }
                },
            }
        )
    )
    return root


def _activate_synthetic_scopes(root: Path) -> tuple[str, ...]:
    from agam.vault_registry import load_registry

    vault_ids = tuple(vault.id for vault in load_registry(root / "registry.json").active)
    stores = {}
    for scope in vault_ids:
        database = root / scope / "v-synthetic" / "graph.db"
        database.parent.mkdir(parents=True)
        database.write_bytes(b"")
        stores[scope] = {
            "path": f"{scope}/v-synthetic/graph.db",
            "sha256": hashlib.sha256(b"").hexdigest(),
            "entities": 0,
            "relationships": 0,
            "properties": 0,
        }
    manifest = {
        "version": "v-synthetic",
        "source_sha256": "1" * 64,
        "source_snapshot_sha256": "2" * 64,
        "staging_sha256": "3" * 64,
        "model": "haiku",
        "created_at": "2026-07-18T00:00:00Z",
        "stores": stores,
    }
    manifests = root / "manifests"
    manifests.mkdir()
    (manifests / "v-synthetic.json").write_text(json.dumps(manifest))
    (root / "active.json").write_text(
        json.dumps(
            {
                "version": "v-synthetic",
                "manifest": "manifests/v-synthetic.json",
            }
        )
    )
    return vault_ids


def test_cli_knowledge_classify_outputs_only_opaque_aggregates(
    monkeypatch, tmp_path, capsys
):
    from agam import cli
    from agam.knowledge_classifier import ClassificationRunSummary

    data_home = tmp_path / ".agam"
    source = tmp_path / "SYNTHETIC_SOURCE_MARKER.db"
    source.touch()
    staging = data_home / "knowledge" / "sealed" / "staging" / "run.db"
    staging.parent.mkdir(parents=True)
    called = {}

    class FakeRunner:
        model = "haiku"

        def __init__(self, *, working_directory, model):
            called["runner"] = (working_directory, model)

    def fake_classify(source_path, staging_path, runner, **kwargs):
        called["classify"] = (source_path, staging_path, runner, kwargs)
        return ClassificationRunSummary(
            run_id="batch_" + "a1" * 12,
            model="haiku",
            source_sha256="1" * 64,
            source_snapshot_sha256="2" * 64,
            staging_sha256="3" * 64,
            total=7,
            accepted=5,
            review=1,
            failed=1,
        )

    monkeypatch.setenv("AGAM_DATA_HOME", str(data_home))
    monkeypatch.setattr(
        "agam.knowledge_classifier.ClaudeCliRunner", FakeRunner
    )
    monkeypatch.setattr("agam.knowledge_classifier.classify_graph", fake_classify)

    rc = cli.main(
        [
            "knowledge",
            "classify",
            "--source",
            str(source),
            "--staging",
            str(staging),
            "--model",
            "haiku",
        ]
    )
    rendered = capsys.readouterr().out
    output = json.loads(rendered)

    assert rc == 0
    assert output == {
        "status": "classified",
        "run_id": "batch_" + "a1" * 12,
        "model": "haiku",
        "source_sha256": "1" * 64,
        "source_snapshot_sha256": "2" * 64,
        "staging_sha256": "3" * 64,
        "counts": {"total": 7, "accepted": 5, "review": 1, "failed": 1},
    }
    assert "SYNTHETIC_SOURCE_MARKER" not in rendered
    assert str(staging) not in rendered
    assert called["classify"][0] == source
    assert Path(called["runner"][0]).name == ".classifier-runner"
    assert Path(called["runner"][0]).parent == staging.parent


def test_cli_knowledge_classify_rejects_staging_outside_sealed_root(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path / ".agam"))
    rc = cli.main(
        [
            "knowledge",
            "classify",
            "--source",
            str(tmp_path / "source.db"),
            "--staging",
            str(tmp_path / "OUTSIDE_MARKER.db"),
            "--model",
            "haiku",
        ]
    )

    assert rc == 1
    rendered = capsys.readouterr().err
    assert json.loads(rendered) == {
        "status": "error",
        "code": "invalid_staging_destination",
    }
    assert "OUTSIDE_MARKER" not in rendered


def test_cli_knowledge_materialize_passes_required_provenance_without_paths(
    monkeypatch, tmp_path, capsys
):
    from agam import cli
    from agam.knowledge_materializer import MaterializationSummary, StoreSummary

    data_home = tmp_path / ".agam"
    source = tmp_path / "SOURCE_PATH_MARKER.db"
    staging = data_home / "knowledge" / "sealed" / "staging" / "run.db"
    guidance_id = "vault_" + "a" * 24
    solutions_id = "vault_" + "b" * 24
    called = {}

    def fake_materialize(*args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs
        return MaterializationSummary(
            version="v-synthetic",
            source_sha256="1" * 64,
            source_snapshot_sha256="2" * 64,
            staging_sha256="3" * 64,
            stores=(
                StoreSummary(guidance_id, "4" * 64, 3, 2, 1),
                StoreSummary(solutions_id, "5" * 64, 4, 1, 2),
            ),
        )

    monkeypatch.setenv("AGAM_DATA_HOME", str(data_home))
    monkeypatch.setattr(
        "agam.knowledge_materializer.materialize_graph", fake_materialize
    )
    rc = cli.main(
        [
            "knowledge",
            "materialize",
            "--source",
            str(source),
            "--staging",
            str(staging),
            "--source-sha256",
            "1" * 64,
            "--source-snapshot-sha256",
            "2" * 64,
            "--staging-sha256",
            "3" * 64,
            "--version",
            "v-synthetic",
        ]
    )
    rendered = capsys.readouterr().out
    output = json.loads(rendered)

    assert rc == 0
    assert output["status"] == "materialized"
    assert output["version"] == "v-synthetic"
    assert set(output["stores"]) == {guidance_id, solutions_id}
    assert output["stores"][guidance_id]["entities"] == 3
    assert "SOURCE_PATH_MARKER" not in rendered
    assert str(staging) not in rendered
    assert called["kwargs"]["source_snapshot_sha256"] == "2" * 64


def test_cli_wire_codex_safe_is_configured_but_requires_hook_review(
    monkeypatch, tmp_path, capsys
):
    from agam import cli
    from agam.codex_permissions_merger import PermissionProfileStatus

    _write_synthetic_scope_policy(tmp_path)
    installed = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path / ".agam"))
    monkeypatch.setattr(
        "agam.agents.CodexAgent.install",
        lambda self, home, *, data_home=None: (
            installed.append((home, data_home))
            or PermissionProfileStatus(True, True, False)
        ),
    )

    rc = cli.main(["wire", "codex"])
    output = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert installed == [(tmp_path, tmp_path / ".agam")]
    assert output == {
        "status": "configured",
        "agent": "codex",
        "vaults": list(
            __import__("agam.vault_registry", fromlist=["load_registry"])
            .load_registry(tmp_path / ".agam" / "knowledge" / "scopes" / "registry.json")
            .agents["codex"]
        ),
        "hook-trust": "review-required",
        "permission-profile": "agam_scoped",
        "permission-profile-state": "select-required",
        "next-actions": ["/hooks", "/permissions"],
    }


def test_cli_wire_codex_then_show_agree_under_custom_data_home(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    home = tmp_path / "home"
    home.mkdir()
    data_root = tmp_path / "data"
    _write_synthetic_scope_policy(data_root)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGAM_DATA_HOME", str(data_root / ".agam"))

    assert cli.main(["wire", "codex"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "configured"
    assert cli.main(["wire", "codex", "--show"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["configured"] is True
    assert report["permission-profile"]["configured"] is True


def test_cli_wire_codex_refuses_missing_policy(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path / ".agam"))
    monkeypatch.setattr(
        "agam.agents.CodexAgent.install",
        lambda *_args: pytest.fail("unsafe wire attempted"),
    )

    rc = cli.main(["wire", "codex"])
    assert rc == 1
    assert json.loads(capsys.readouterr().err)["code"] == (
        "knowledge_policy_unavailable"
    )


@pytest.mark.parametrize("capability", ["boot-injection", "capture"])
def test_cli_wire_codex_refuses_forbidden_capabilities(
    monkeypatch, tmp_path, capsys, capability
):
    from agam import cli

    root = _write_synthetic_scope_policy(tmp_path)
    config = root / "config.json"
    policy = json.loads(config.read_text(encoding="utf-8"))
    policy["agents"]["codex"][capability] = True
    config.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path / ".agam"))
    monkeypatch.setattr(
        "agam.agents.CodexAgent.install",
        lambda *_args: pytest.fail("unsafe wire attempted"),
    )

    rc = cli.main(["wire", "codex"])

    assert rc == 1
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "knowledge_policy_unavailable",
    }


def test_cli_wire_show_is_read_only_and_content_free(
    monkeypatch, tmp_path, capsys
):
    from agam import cli

    root = _write_synthetic_scope_policy(tmp_path)
    vault_ids = _activate_synthetic_scopes(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGAM_DATA_HOME", str(tmp_path / ".agam"))
    monkeypatch.setattr(
        "agam.agents.CodexAgent.install",
        lambda *_args: pytest.fail("--show mutated wiring"),
    )

    rc = cli.main(["wire", "codex", "--show"])
    rendered = capsys.readouterr().out
    output = json.loads(rendered)

    assert rc == 0
    assert output["agent"] == "codex"
    assert output["active_version"] == "v-synthetic"
    assert output["scopes"] == list(vault_ids)
    assert output["capabilities"] == {
        "recall": True,
        "boot-injection": False,
        "capture": False,
    }
    assert output["hook-trust"] in {"unknown", "not-configured"}
    assert "graph.db" not in rendered
    assert str(root) not in rendered


def test_cli_history_is_listed_and_dispatched_to_history_cli(tmp_path, capsys):
    """`agam history` bypasses the main parser and runs agam.history_cli."""
    import json

    from agam import cli

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    assert "history" in capsys.readouterr().out

    rc = cli.main(
        ["history", "status", "--agent", "claude", "--root", str(tmp_path / "none")]
    )
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_available"] is False
    assert status["capture_enabled"] is False
    assert status["recall_enabled"] is False
