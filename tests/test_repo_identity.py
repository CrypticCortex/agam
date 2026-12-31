"""Repository identity: linked worktrees and listed clones resolve to a configured source."""

import json
import os
import subprocess

import pytest

from agam import conversations
from agam.repo_identity import _remote_key, canonical_cwd


def git(where, *args):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(where), *args],
                          check=True, capture_output=True, text=True, env=environment).stdout


def repository(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "app.py").write_text("x = 1\n")
    git(path, "add", "src/app.py")
    git(path, "commit", "-qm", "first")
    return path


def write_identity(root, remotes, mode=0o600):
    path = root / "identity.json"
    path.write_text(json.dumps({"version": 1, "remotes": remotes}))
    path.chmod(mode)


@pytest.fixture
def worktree(history, tmp_path):
    root, project, _ = history
    repository(project)
    linked = tmp_path / "linked"
    git(project, "worktree", "add", "-q", str(linked))
    return linked


@pytest.fixture
def clone(history, tmp_path):
    repository(history[1])
    copy = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(history[1]), str(copy))
    git(copy, "remote", "set-url", "origin", "https://bob:s3cret@github.com/org/app.git")
    return copy


def resolve(history, cwd):
    return canonical_cwd(history[0], conversations.load_policy(history[0]), str(cwd))


def test_linked_worktree_resolves_to_its_main_checkout(history, worktree):
    assert resolve(history, worktree) == str(history[1])
    assert resolve(history, worktree / "src") == str(history[1] / "src")


def test_relative_pointers_resolve(history, worktree):
    entry = history[1] / ".git" / "worktrees" / "linked"
    (worktree / ".git").write_text("gitdir: " + os.path.relpath(entry, worktree) + "\n")
    (entry / "gitdir").write_text(os.path.relpath(worktree / ".git", entry) + "\n")
    assert resolve(history, worktree) == str(history[1])


def test_paths_inside_a_source_and_unrelated_paths_are_unchanged(history, tmp_path):
    repository(history[1])
    inside = history[1] / ".worktrees" / "x"
    git(history[1], "worktree", "add", "-q", str(inside))
    for cwd in (inside, history[1] / "src", tmp_path, "relative", ""):
        assert resolve(history, cwd) == str(cwd)
    assert canonical_cwd(history[0], None, str(inside)) == str(inside)


def test_directory_that_falsely_claims_a_parent_is_unchanged(history, worktree, tmp_path):
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / ".git").write_text((worktree / ".git").read_text())
    assert resolve(history, fake) == str(fake)


def test_claim_on_the_repository_itself_is_unchanged(history, worktree, tmp_path):
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {history[1] / '.git'}\n")
    assert resolve(history, fake) == str(fake)


@pytest.mark.parametrize("name", ["gitdir", "commondir"])
def test_symlinked_or_oversized_git_files_are_refused(history, worktree, tmp_path, name):
    entry = history[1] / ".git" / "worktrees" / "linked" / name
    original = entry.read_text()
    entry.write_text(original.rstrip("\n") + " " * 10000)
    assert resolve(history, worktree) == str(worktree)
    moved = tmp_path / "moved"
    moved.write_text(original)
    entry.unlink()
    entry.symlink_to(moved)
    assert resolve(history, worktree) == str(worktree)


def test_symlinked_git_marker_is_refused(history, worktree, tmp_path):
    marker = worktree / ".git"
    marker.rename(tmp_path / "marker")
    marker.symlink_to(tmp_path / "marker")
    assert resolve(history, worktree) == str(worktree)


def test_worktree_maps_into_the_nested_source_that_owns_the_path(history, nested, tmp_path):
    root, projects = history[0], repository(nested)
    linked = tmp_path / "linked"
    git(projects, "worktree", "add", "-q", str(linked))
    (linked / "private").mkdir(exist_ok=True)
    policy = conversations.load_policy(root)
    mapped = canonical_cwd(root, policy, str(linked / "private"))
    assert mapped == str(projects / "private")
    assert conversations._source(policy, "claude", mapped) == "private"
    # codex may not write the nested source, so the broader one must not stand in.
    assert conversations._source(policy, "codex", mapped) is None


def test_nested_source_named_through_a_symlink_still_owns_its_path(history, nested, tmp_path):
    root, config = history[0], history[2]
    repository(nested)
    (tmp_path / "alias").symlink_to(nested / "private")
    config["sources"]["private"]["root"] = str(tmp_path / "alias")
    (root / "config.json").write_text(json.dumps(config))
    linked = tmp_path / "linked"
    git(nested, "worktree", "add", "-q", str(linked))
    (linked / "private").mkdir()
    assert resolve(history, linked / "private") == str(tmp_path / "alias")


def test_clone_needs_its_remote_listed(history, clone):
    assert resolve(history, clone) == str(clone)
    write_identity(history[0], {"https://github.com/org/other": str(history[1])})
    assert resolve(history, clone) == str(clone)
    write_identity(history[0], {"git@github.com:org/app.git": str(history[1])})
    assert resolve(history, clone / "src") == str(history[1] / "src")


def test_worktree_of_a_listed_clone_resolves(history, clone, tmp_path):
    write_identity(history[0], {"https://github.com/org/app": str(history[1])})
    git(clone, "worktree", "add", "-q", str(tmp_path / "second"))
    assert resolve(history, tmp_path / "second" / "src") == str(history[1] / "src")


def test_only_origin_identifies_a_clone(history, clone):
    write_identity(history[0], {"https://github.com/org/app": str(history[1])})
    git(clone, "remote", "rename", "origin", "upstream")
    assert resolve(history, clone) == str(clone)


def test_untrusted_or_invalid_identity_is_ignored(history, clone, tmp_path):
    listed = {"https://github.com/org/app": str(history[1])}
    for mode in (0o644, 0o666):
        write_identity(history[0], listed, mode=mode)
        assert resolve(history, clone) == str(clone)
    path = history[0] / "identity.json"
    path.unlink()
    (tmp_path / "elsewhere.json").write_text(json.dumps({"version": 1, "remotes": listed}))
    path.symlink_to(tmp_path / "elsewhere.json")
    assert resolve(history, clone) == str(clone)
    path.unlink()
    path.write_text("{")
    assert resolve(history, clone) == str(clone)


def test_listed_checkout_outside_every_source_is_ignored(history, clone, tmp_path):
    write_identity(history[0], {"https://github.com/org/app": str(tmp_path / "nowhere")})
    assert resolve(history, clone) == str(clone)


@pytest.mark.parametrize("url", [
    "https://github.com/org/app", "https://bob:s3cret@GitHub.com/org/app.git/", "ssh://git@github.com:22/org/app.git",
    "git@github.com:org/app.git",
])
def test_remote_spellings_share_one_key_without_credentials(url):
    assert _remote_key(url) == "github.com/org/app"


@pytest.mark.parametrize("url", ["/srv/app.git", "file:///srv/app", "https://github.com/org/app?token=x", "https://h:bad/x", None])
def test_other_remotes_have_no_key(url):
    assert _remote_key(url) is None
