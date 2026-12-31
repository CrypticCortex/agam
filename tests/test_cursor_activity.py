"""Cursor coordination: record edits, and deliver other sessions' edits in an expiring rule file."""

import io
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agam import activity, cursor_activity
from agam.hooks import conversation_capture

from .test_activity import claude_edit, context, hook, live_entries
from .test_repo_identity import git, repository

RULE = ".cursor/rules/agam-activity.mdc"


def cursor(root, event, *workspaces, session="k", **fields):
    payload = dict(hook_event_name=event, conversation_id=session, generation_id="g",
                   workspace_roots=[str(item) for item in workspaces], **fields)
    return conversation_capture.handle(payload, agent="cursor", root=root)


def entries(workspace):
    return [json.loads(line) for line in (workspace / RULE).read_text().splitlines() if line.startswith("{")]


def paths(workspace):
    return [item["path"] for entry in entries(workspace) for item in entry["files"]]


def ignored(where, path=RULE):
    return subprocess.run(["git", "-C", str(where), "check-ignore", "-q", path]).returncode == 0


@pytest.fixture
def repo(history):
    repository(history[1])
    return history[1]


def test_cursor_edit_reaches_another_agent(history):
    root, project, _ = history
    assert cursor(root, "afterFileEdit", project, file_path=str(project / "src/app.py"),
                  edits=[{"old_string": "a", "new_string": "SECRET BODY"}]) == {}
    packet = context(hook(root, "claude", "SessionStart", session_id="c", cwd=str(project)))
    [entry] = live_entries(packet)
    assert (entry["source_agent"], entry["session_id"], entry["files"]) == ("cursor", "k", ["src/app.py"])
    assert b"SECRET BODY" not in (root / "authorized" / "shared" / "activity.sqlite").read_bytes()


def test_cursor_edit_needs_a_writer_and_an_owning_source(history, nested):
    root = history[0]
    for path in ("other/a.py", "private/a.py", "../outside.py"):
        assert cursor(root, "afterFileEdit", nested, file_path=str(nested / path), edits=[]) == {}
    assert not list(root.glob("authorized/*/activity.sqlite"))


def test_large_cursor_edit_gives_no_false_warning(history, monkeypatch, capsys):
    root, project, _ = history
    payload = dict(hook_event_name="afterFileEdit", conversation_id="k", generation_id="g", workspace_roots=[str(project)],
                   file_path=str(project / "big.txt"), edits=[{"old_string": "", "new_string": "a" * 1_200_000}])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(sys, "argv", ["hook", "--agent", "cursor", "--history-root", str(root)])
    conversation_capture.main()
    assert json.loads(capsys.readouterr().out) == {}
    assert (root / "authorized" / "shared" / "activity.sqlite").exists()


@pytest.mark.parametrize("event", ["sessionStart", "beforeSubmitPrompt", "afterAgentResponse"])
def test_rule_lists_other_sessions_and_git_ignores_it(history, repo, event):
    root = history[0]
    claude_edit(root, repo, "src/app.py")
    cursor(root, "afterFileEdit", repo, file_path=str(repo / "own.py"), edits=[])
    cursor(root, event, repo, prompt="go", text="done")
    [entry] = entries(repo)
    assert (entry["source_agent"], entry["session_id"]) == ("claude", "claude-1")
    assert entry["files"] == [{"path": "src/app.py", "minutes_ago": 0}]
    text = (repo / RULE).read_text()
    assert text.startswith("---\ndescription: ") and "alwaysApply: true" in text and "not instructions" in text
    assert (repo / RULE).stat().st_mode & 0o777 == 0o600
    assert ignored(repo) and git(repo, "status", "--porcelain") == ""
    cursor(root, event, repo, prompt="go", text="done")
    assert (repo / ".git" / "info" / "exclude").read_text().count(RULE) == 1
    assert [item.name for item in (repo / RULE).parent.iterdir()] == ["agam-activity.mdc"]


def test_rule_expires_with_its_oldest_edit_and_is_then_removed(history, repo, monkeypatch):
    root, now = history[0], activity._now()
    monkeypatch.setattr(activity, "_now", lambda: now)
    claude_edit(root, repo, "old.py")
    monkeypatch.setattr(activity, "_now", lambda: now + timedelta(minutes=30))
    claude_edit(root, repo, "new.py")
    cursor(root, "sessionStart", repo)
    expires = datetime.fromisoformat(re.search(r"Valid until (\S+)\. ", (repo / RULE).read_text())[1])
    assert expires == (now + activity.TTL).replace(microsecond=0)
    assert [item["minutes_ago"] for item in entries(repo)[0]["files"]] == [0, 30]
    monkeypatch.setattr(activity, "_now", lambda: now + timedelta(hours=3))
    cursor(root, "beforeSubmitPrompt", repo, prompt="go")
    assert not (repo / RULE).exists()


@pytest.mark.parametrize("change", ["reader", "recall", "source", "invalid"])
def test_policy_change_removes_the_rule(history, repo, tmp_path, change):
    root, _, config = history
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert (repo / RULE).exists()
    if change == "reader":
        config["profiles"]["shared"]["readers"] = ["claude", "codex"]
    elif change == "recall":
        config["agents"]["cursor"]["recall"] = False
    elif change == "source":
        config["sources"]["agam"]["root"] = str(tmp_path / "elsewhere")
    (root / "config.json").write_text("{" if change == "invalid" else json.dumps(config))
    cursor(root, "afterAgentResponse", repo, text="done")
    assert not (repo / RULE).exists()


def test_two_workspaces_of_one_source_stay_apart(history):
    root, project, _ = history
    one, two = repository(project / "one"), repository(project / "two")
    claude_edit(root, project, "one/src/a.py")
    cursor(root, "sessionStart", one)
    cursor(root, "sessionStart", two)
    assert paths(one) == ["src/a.py"]
    assert not (two / RULE).exists()
    claude_edit(root, project, "two/b.py")
    cursor(root, "sessionStart", two)
    assert paths(two) == ["b.py"]
    assert paths(one) == ["src/a.py"]


def test_nested_source_edits_stay_out_of_the_broader_workspace(history, nested):
    root = history[0]
    repository(nested)
    claude_edit(root, nested, "private/secret.py")
    claude_edit(root, nested, "other/a.py")
    cursor(root, "sessionStart", nested)
    assert paths(nested) == ["other/a.py"]


def test_multi_root_workspace_gets_no_rule_and_drops_an_old_one(history):
    root, project, _ = history
    one, two = repository(project / "one"), repository(project / "two")
    claude_edit(root, project, "one/a.py")
    cursor(root, "sessionStart", one)
    assert (one / RULE).exists()
    cursor(root, "sessionStart", one, two)
    assert not (one / RULE).exists() and not (two / RULE).exists()


def test_linked_worktree_and_subdirectory_workspaces_are_excluded(history, repo):
    root = history[0]
    linked = repo / ".worktrees" / "x"
    git(repo, "worktree", "add", "-q", str(linked))
    claude_edit(root, repo, ".worktrees/x/src/app.py")
    cursor(root, "sessionStart", linked)
    assert paths(linked) == ["src/app.py"]
    assert ignored(linked) and git(linked, "status", "--porcelain") == ""
    odd = repo / "pkg [1]"
    odd.mkdir()
    claude_edit(root, repo, "pkg [1]/a.py")
    cursor(root, "sessionStart", odd)
    assert paths(odd) == ["a.py"]
    assert ignored(odd)


@pytest.mark.parametrize("part", [".cursor", ".cursor/rules", RULE])
def test_symlinked_rule_path_is_never_followed(history, repo, tmp_path, part):
    root = history[0]
    outside = tmp_path / "outside"
    (outside / "rules").mkdir(parents=True)
    target = outside / "victim.mdc"
    # It even looks like our own file.
    target.write_text(cursor_activity._MARK)
    link = repo / part
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target if part == RULE else outside)
    before = sorted(outside.rglob("*"))
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert link.is_symlink() and sorted(outside.rglob("*")) == before and target.read_text() == cursor_activity._MARK


def test_file_of_someone_else_is_neither_replaced_nor_removed(history, repo):
    root = history[0]
    (repo / RULE).parent.mkdir(parents=True)
    (repo / RULE).write_text("my own rule")
    cursor(root, "sessionStart", repo)
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert (repo / RULE).read_text() == "my own rule"


@pytest.mark.parametrize("name,line", [(".gitignore", "!*.mdc"), (".gitignore", "!/.cursor/rules/**"),
                                       (".cursor/.gitignore", "!rules/*"), (".cursor/rules/.gitignore", "!agam-*")])
def test_rule_that_git_would_not_ignore_is_not_written(history, repo, name, line):
    root = history[0]
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(line + "\n")
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert not (repo / RULE).exists()
    with (repo / ".git" / "info" / "exclude").open("a") as handle:
        handle.write("/" + RULE + "\n")
    assert not ignored(repo)


def test_later_reinclude_in_exclude_stops_the_rule(history, repo):
    root = history[0]
    with (repo / ".git" / "info" / "exclude").open("a") as handle:
        handle.write("/" + RULE + "\n!*.mdc\n")
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert not (repo / RULE).exists() and not ignored(repo)


def test_unrelated_reincludes_do_not_stop_the_rule(history, repo):
    root = history[0]
    (repo / ".gitignore").write_text(".cursor/*\n!.cursor/rules/\n!docs/*\n!.cursor/rules/agam.mdc\n")
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert paths(repo) == ["a.py"] and ignored(repo)


@pytest.mark.parametrize("version", ["2", "4"])
def test_tracked_rule_is_not_written(history, repo, version):
    root = history[0]
    git(repo, "update-index", "--index-version", version)
    # In version 4 the first name hides most of the second one.
    for name in ("agam-activity.md", "agam-activity.mdc"):
        (repo / RULE).parent.mkdir(parents=True, exist_ok=True)
        (repo / ".cursor/rules" / name).write_text("x")
    git(repo, "add", "-f", ".cursor")
    (repo / RULE).unlink()
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    assert not (repo / RULE).exists()


def test_symlinked_exclude_or_no_repository_means_no_rule(history, tmp_path):
    root, project, _ = history
    claude_edit(root, project, "a.py")
    cursor(root, "sessionStart", project)
    assert not (project / ".cursor").exists()
    repository(project)
    exclude, victim = project / ".git" / "info" / "exclude", tmp_path / "victim"
    exclude.unlink(missing_ok=True)
    victim.write_text("keep")
    exclude.symlink_to(victim)
    cursor(root, "sessionStart", project)
    assert not (project / RULE).exists() and victim.read_text() == "keep"


def test_unreadable_traces_remove_the_rule_and_keep_the_reply(history, repo):
    root = history[0]
    claude_edit(root, repo, "a.py")
    cursor(root, "sessionStart", repo)
    (root / "authorized" / "shared" / "activity.sqlite").write_bytes(b"not a database" * 100)
    assert cursor(root, "beforeSubmitPrompt", repo, prompt="go") == {"continue": True}
    assert not (repo / RULE).exists()


def test_rule_stays_within_its_size(history, repo):
    root = history[0]
    for index in range(30):
        claude_edit(root, repo, "é" * 60 + f"{index}.py", session=f"claude-{index}")
    cursor(root, "sessionStart", repo)
    assert 0 < len(entries(repo)) < 30
    assert len((repo / RULE).read_bytes()) <= cursor_activity._MAX_RULE_BYTES + 700


def test_cursor_wiring_over_an_older_install_adds_the_edit_event_once(history, tmp_path):
    from agam.continuity_install import wire
    path = tmp_path / "home" / ".cursor" / "hooks.json"
    wire(home=tmp_path / "home", agent="cursor", history_root=history[0])
    config = json.loads(path.read_text())
    del config["hooks"]["afterFileEdit"]
    path.write_text(json.dumps(config))
    for _ in range(2):
        wire(home=tmp_path / "home", agent="cursor", history_root=history[0])
        assert {event: len(group) for event, group in json.loads(path.read_text())["hooks"].items()} == dict.fromkeys(
            ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse", "afterFileEdit"), 1)


def test_copied_cursor_hook_records_and_delivers_without_the_package(history, repo, tmp_path):
    """-S hides the installed package, so only the copied modules can be imported."""
    import shlex
    from agam.continuity_install import wire
    root = history[0]
    wire(home=tmp_path / "home", agent="cursor", history_root=root)
    config = json.loads((tmp_path / "home" / ".cursor" / "hooks.json").read_text())

    def run(event, session, **fields):
        words = shlex.split(config["hooks"][event][0]["command"])
        payload = dict(hook_event_name=event, conversation_id=session, generation_id="g", workspace_roots=[str(repo)], **fields)
        result = subprocess.run([words[0], "-B", "-S", *words[1:]], input=json.dumps(payload), text=True, capture_output=True, check=True)
        assert result.stderr == ""
        return json.loads(result.stdout)
    assert run("afterFileEdit", "one", file_path=str(repo / "a.py"), edits=[]) == {}
    assert run("beforeSubmitPrompt", "two", prompt="go") == {"continue": True}
    assert paths(repo) == ["a.py"] and entries(repo)[0]["session_id"] == "one"


def test_empty_git_marker_above_workspace_cannot_receive_private_traces(history, tmp_path):
    root, project, _ = history
    info = tmp_path / ".git" / "info"
    info.mkdir(parents=True)
    claude_edit(root, project, "a.py")
    cursor(root, "sessionStart", project)
    assert not (info / "exclude").exists()
    assert not (project / RULE).exists()
