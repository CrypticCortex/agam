"""Explicit history commands can check a tracked file. Prompt hooks never call Git."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import conversations, history_view, recall_receipts, repo_identity, work_memory
    from .continuity import _project
else:
    import conversations
    import history_view
    import recall_receipts
    import repo_identity
    import work_memory
    from continuity import _project

_MAX_BYTES = 4 * 1024 * 1024
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _git(top, *args):
    # Use only index and object metadata. Do not run a user's filters, hooks,
    # credential helpers or fsmonitor, or fetch missing objects in partial clones.
    result = subprocess.run(
        ["git", "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false",
         "-c", "core.hooksPath=/dev/null", *args], cwd=top,
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
             "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=2,
    )
    if len(result.stdout) > _MAX_BYTES:
        raise ValueError("git_output_too_large")
    return result.stdout


def _location(root, policy, agent, cwd, *, write=False):
    if not policy or not Path(cwd).is_absolute():
        raise ValueError("invalid_source")
    settings = policy["agents"].get(agent, {})
    profile = policy["profiles"].get(settings.get("profile"), {})
    if not settings.get("recall") or agent not in profile.get("readers", []):
        raise ValueError("reader_denied")
    canonical = conversations.canonical_cwd(root, policy, str(cwd))
    source, _ = _project(policy, agent, canonical, "")
    if not source or (write and (not settings["capture"] or conversations._source(policy, agent, canonical) != source)):
        raise ValueError("source_denied")
    checkout = repo_identity.checkout(cwd)
    if not checkout:
        raise ValueError("not_a_checkout")
    top = checkout.top
    # The checkout top itself can sit outside a narrow configured source.
    mapped = Path(canonical)
    for _ in Path(cwd).resolve().relative_to(top).parts:
        mapped = mapped.parent
    # Disambiguate separate repositories below one source. Worktrees and
    # explicitly registered clones have the same canonical root.
    return source, top, conversations._digest(str(mapped))


def _validate(path):
    if (not isinstance(path, str) or not path or os.path.isabs(path) or len(os.fsencode(path)) > 400
            or any(p in {"", ".", "..", ".git"} for p in path.split("/"))
            or any(ord(c) < 32 for c in path) or conversations.redact(path) != path):
        raise ValueError("invalid_path")


def _digest(root, policy, agent, source, top, path, *, limit=_MAX_BYTES):
    _validate(path)
    target = top / path
    mapped = conversations.canonical_cwd(root, policy, str(target))
    owner, _ = _project(policy, agent, mapped, "")
    if owner != source or repo_identity.checkout(target.parent) != repo_identity.checkout(top):
        raise ValueError("path_denied")
    # Open each component relative to a pinned directory. In particular a
    # file that was safe on capture may now be a symlink in a different checkout.
    directory = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(top, directory)
    try:
        for part in Path(path).parts[:-1]:
            child = os.open(part, directory, dir_fd=fd)
            os.close(fd)
            fd = child
        file = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("path_denied") from None
    finally:
        os.close(fd)
    with os.fdopen(file, "rb") as stream:
        before = os.fstat(file)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("unsupported_file")
        content = stream.read(limit + 1)
        after = os.fstat(file)
        if len(content) != before.st_size or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError("file_changed")
        return hashlib.sha256(content).hexdigest()


def anchor(root, *, agent, cwd, path):
    """Return a single-line evidence field for an explicit decision or failure."""
    try:
        _validate(path)
        policy = conversations.load_policy(root)
        source, top, repo = _location(root, policy, agent, cwd, write=True)
        relative = str((Path(cwd).resolve() / path).relative_to(top))
        _validate(relative)
        mapped = conversations.canonical_cwd(root, policy, str(top / relative))
        source_path = str(Path(mapped).relative_to(policy["sources"][source]["root"]))
        _validate(source_path)
        names = _git(top, "ls-files", "-z", "--", relative)
        if names != os.fsencode(relative) + b"\0":
            raise ValueError("not_tracked")
        digest = _digest(root, policy, agent, source, top, relative)
        commit = _git(top, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
        if not digest or not _COMMIT.fullmatch(commit) or conversations.load_policy(root) != policy:
            raise ValueError("invalid_reference")
        return json.dumps({"repo": repo, "path": relative, "source_path": source_path,
                           "sha256": digest, "commit": commit},
                          ensure_ascii=False, separators=(",", ":"))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("unsupported_code_evidence") from None


def _rename(top, commit, path):
    """Only exact staged or committed renames are evidence of a move."""
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("invalid_revision")
    changes = _git(top, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--find-renames=100%",
                   "--name-status", "--diff-filter=R", "-z", commit, "--").split(b"\0")
    for status, old, new in zip(*[iter(changes)] * 3):
        if status == b"R100" and old == os.fsencode(path):
            return os.fsdecode(new)
    return None


def check(root, *, agent, cwd, event_id):
    """Inspect a current, authorized note only. Text from a transcript cannot request a read."""
    policy = conversations.load_policy(root)
    denied = {"status": "denied"}
    if not event_id:
        return denied
    try:
        source, top, repo = _location(root, policy, agent, cwd)
        with history_view.reader(root, agent, policy) as view:
            notes = view.search(project=source, event_id=event_id)
            if not notes or not work_memory.explicit_note(notes[0]):
                return denied
            parsed = work_memory.parse(notes[0]["text"], explicit=True)
            if not parsed or parsed[1] not in {"decision", "failure"} or "Evidence" not in parsed[2]:
                return denied
            ref = json.loads(parsed[2]["Evidence"])
            if not isinstance(ref, dict) or ref.get("repo") != repo:
                return denied
            path = ref["path"]
            result = {"status": "ok", "state": "unknown", "path": path,
                      "checked_at": datetime.now(timezone.utc).isoformat()}
            try:
                current = _digest(root, policy, agent, source, top, path)
                if current is not None:
                    result["state"] = "unchanged" if current == ref["sha256"] else "changed"
                else:
                    moved = _rename(top, ref["commit"], path)
                    moved_digest = _digest(root, policy, agent, source, top, moved) if moved else None
                    if moved_digest:
                        result.update(state="moved", moved_to=moved,
                                      content="unchanged" if moved_digest == ref["sha256"] else "changed")
                    else:
                        result["state"] = "missing"
            except (OSError, subprocess.SubprocessError):
                pass  # Git unavailable or revision absent in this clone.
        return result
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return denied


def before_edit(root, *, agent, session, cwd, paths):
    """Check at most two small files from the tool payload. Never execute Git here."""
    if not session or not cwd or not paths:
        return ""
    policy = conversations.load_policy(root)
    source, top, repo = _location(root, policy, agent, cwd)
    targets = {os.path.relpath(os.path.join(cwd, path), top) for path in paths[:6]}
    # Restrict the scan to explicit references from this source. Paths supplied
    # in messages cannot request a file read, even if the message looks like a note.
    with history_view.reader(root, agent, policy) as view:
        notes = view.search(project=source, query="Evidence", line="Evidence", limit=32)
    checked = {}
    for note in notes:
        if note.get("kind") not in {"decision", "failure"} or not work_memory.explicit_note(note):
            continue
        parsed = work_memory.parse(note["text"], explicit=True)
        if not parsed or "Evidence" not in parsed[2]:
            continue
        ref = json.loads(parsed[2]["Evidence"])
        if not isinstance(ref, dict) or ref.get("repo") != repo or ref.get("path") not in targets:
            continue
        path = ref["path"]
        if path not in checked:
            if len(checked) == 2:
                continue
            checked[path] = _digest(root, policy, agent, source, top, path, limit=256 * 1024)
        digest = checked[path]
        state = "missing" if digest is None else "unchanged" if digest == ref.get("sha256") else "changed"
        row = {k: note[k] for k in ("event_id", "source_id", "source_agent", "session_id", "kind", "work", "text")}
        row["file_state"] = state
        hint = ("Agam file evidence (quoted, advisory). Verify the decision or failure before reuse.\n"
                + json.dumps(row, ensure_ascii=False))
        if len(hint.encode()) > 1536:
            continue
        if recall_receipts.file_transition(root, policy, agent, source, session, note["event_id"], top, state):
            return hint if conversations.load_policy(root) == policy else ""
    return ""
