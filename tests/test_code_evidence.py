"""Only a deliberate history note can name a tracked file for drift inspection."""

import json

import pytest

from agam import conversations, work_memory
from tests import test_repo_identity
from tests.test_repo_identity import git, repository

worktree = test_repo_identity.worktree


def remember(history, name="src/app.py", *, cwd=None, kind="decision"):
    from agam import code_evidence
    root, project, _ = history
    writer = dict(agent="claude", cwd=str(cwd or project))
    reference = code_evidence.anchor(root, path=name, **writer)
    note = work_memory.format_note(kind, "PR-42", {
        "Decision": "Run serially", "Tried": "Parallel", "Failed because": "lock", "Evidence": reference,
    })
    result = conversations.capture(root, session_id="writer", turn_id="note", role="assistant",
                                   text=note, note=True, **writer)
    assert result["status"] == "ready"
    return result["event_id"]


def inspect(history, event_id, cwd=None, agent="codex"):
    from agam import code_evidence
    root, project, _ = history
    return code_evidence.check(root, agent=agent, cwd=str(cwd or project), event_id=event_id)


def test_reference_follows_bytes_in_this_checkout_even_when_head_or_worktree_differs(history, worktree):
    _, project, _ = history
    event = remember(history, "app.py", cwd=project / "src")
    first = inspect(history, event)
    assert first["state"] == "unchanged" and first["path"] == "src/app.py" and first["checked_at"]
    git(project, "commit", "--allow-empty", "-qm", "unrelated")
    assert inspect(history, event)["state"] == "unchanged"
    (worktree / "src/app.py").write_text("x = 2\n")
    assert inspect(history, event, worktree)["state"] == "changed"
    assert inspect(history, event)["state"] == "unchanged"
    # A note authored on a dirty checkout must describe the bytes the writer actually saw.
    dirty = remember(history, cwd=worktree, kind="failure")
    assert inspect(history, dirty, worktree)["state"] == "unchanged"
    assert inspect(history, dirty)["state"] == "changed"
    assert "x = 2" not in json.dumps(conversations.search(history[0], agent="codex"))


def test_tracked_rename_deletion_and_revocation(history):
    root, project, config = history
    repository(project)
    event = remember(history)
    git(project, "mv", "src/app.py", "src/main.py")
    moved = inspect(history, event)
    assert moved["state"] == "moved" and moved["moved_to"] == "src/main.py"
    git(project, "commit", "-qm", "rename")
    assert inspect(history, event)["state"] == "moved"
    (project / "src/main.py").write_text("now dirty")
    assert inspect(history, event)["content"] == "changed"
    (project / "src/main.py").unlink()
    assert inspect(history, event)["state"] == "missing"
    config["agents"]["codex"]["recall"] = False
    (root / "config.json").write_text(json.dumps(config))
    assert inspect(history, event) == {"status": "denied"}


def test_no_untracked_paths_or_symlinks_or_nested_sources(history):
    from agam import code_evidence
    root, project, config = history
    repository(project)
    (project / "other").write_text("ignored")
    (project / "linked").symlink_to(project / "src/app.py")
    git(project, "add", "linked")
    for path in ("../project/src/app.py", "other", "linked", ".git/config", ":(glob)*", str(project / "src/app.py")):
        with pytest.raises(ValueError):
            code_evidence.anchor(root, agent="claude", cwd=str(project), path=path)
    event = remember(history)
    config["sources"]["private"] = {"root": str(project / "src"), "writers": ["cursor"]}
    (root / "config.json").write_text(json.dumps(config))
    conversations.rebuild_views(root)
    with pytest.raises(ValueError):
        remember(history)
    assert inspect(history, event) == {"status": "denied"}


def test_cannot_cross_repositories_in_a_shared_parent_or_follow_retracted_notes(history, tmp_path):
    root, project, config = history
    for path in (project, tmp_path / "second"):
        repository(path)
    config["sources"]["agam"]["root"] = str(tmp_path)
    (root / "config.json").write_text(json.dumps(config))
    event = remember(history)
    assert inspect(history, event, tmp_path / "second") == {"status": "denied"}
    conversations.retract(root, agent="claude", cwd=str(project), session_id="writer")
    assert inspect(history, event) == {"status": "denied"}


def test_symlink_swap_and_rename_into_restricted_source_never_read_target(history):
    root, project, config = history
    repository(project)
    event = remember(history)
    (project / "private").mkdir()
    config["sources"]["private"] = {"root": str(project / "private"), "writers": ["cursor"]}
    (root / "config.json").write_text(json.dumps(config))
    conversations.rebuild_views(root)
    git(project, "mv", "src/app.py", "private/hidden.py")
    assert "hidden" not in json.dumps(inspect(history, event))
    (project / "src/app.py").symlink_to(project / "private/hidden.py")
    assert inspect(history, event) == {"status": "denied"}

def test_checkout_can_enclose_a_narrow_source(history, worktree):
    root, project, policy = history
    policy["sources"]["agam"]["root"] = str(project / "src")
    (root / "config.json").write_text(json.dumps(policy))
    event = remember(history, "app.py", cwd=project / "src")
    assert inspect(history, event, worktree / "src")["state"] == "unchanged"
    (note,) = conversations.search(root, agent="codex", event_id=event)
    evidence = json.loads(work_memory.parse(note["text"], explicit=True)[2]["Evidence"])
    assert evidence["source_path"] == "app.py"


def test_history_cli_stores_then_checks_a_reference(history, capsys):
    from agam import cli

    root, project, _ = history
    repository(project)
    shared = ["--root", str(root), "--cwd", str(project)]
    assert cli.main(["history", "decision", "Run serially", "--topic", "storage", "--work", "PR-42",
                     "--path", "src/app.py", "--agent", "claude", "--session", "s1", *shared]) == 0
    event_id = json.loads(capsys.readouterr().out)["event_id"]
    assert cli.main(["history", "check", "--event-id", event_id, "--agent", "codex", *shared]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "unchanged"


def test_pre_edit_hints_follow_state_changes_separately_in_each_checkout(history, worktree):
    from agam import code_evidence
    root, project, _ = history
    event = remember(history)

    def hint(cwd=project):
        return code_evidence.before_edit(root, agent="codex", session="reader", cwd=str(cwd), paths=["src/app.py"])

    file = project / "src/app.py"
    original = file.read_bytes()
    assert event in hint()
    assert not hint()
    assert event in hint(worktree)
    file.write_text("dirty")
    assert "changed" in hint()
    assert not hint()
    file.write_bytes(original)
    assert "unchanged" in hint()
    file.write_text("dirty")
    assert event in hint()
    assert not hint(worktree)
