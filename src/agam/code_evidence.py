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
    from . import conversations, evidence_claims, history_view, recall_receipts, repo_identity, work_memory
    from .continuity import _project
else:
    import conversations
    import evidence_claims
    import history_view
    import recall_receipts
    import repo_identity
    import work_memory
    from continuity import _project

_MAX_BYTES = 4 * 1024 * 1024
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


class _Unreadable(ValueError):
    """A permitted file cannot currently be assessed within its read budget."""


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


def _read(root, policy, agent, source, top, path, *, limit=_MAX_BYTES):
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
            raise _Unreadable("unsupported_file")
        content = stream.read(limit + 1)
        after = os.fstat(file)
        if len(content) != before.st_size or before.st_ctime_ns != after.st_ctime_ns:
            raise _Unreadable("file_changed")
        return content


def anchor(root, *, agent, cwd, path, selector=None, expected=None, test_result=None):
    """Snapshot up to four explicit tracked paths, including uncommitted bytes."""
    try:
        paths = path if isinstance(path, list) else [path]
        if not 1 <= len(paths) <= 4 or len(set(paths)) != len(paths) or (expected is not None and not selector):
            raise ValueError("invalid_files")
        policy = conversations.load_policy(root)
        source, top, repo = _location(root, policy, agent, cwd, write=True)
        files, claim = [], None
        names = []
        for name in paths:
            _validate(name)
            names.append(str((Path(cwd).resolve() / name).relative_to(top)))
        tracked = _git(top, "ls-files", "-z", "--", *names)
        if sorted(tracked.split(b"\0")) != sorted([b"", *map(os.fsencode, names)]):
            raise ValueError("not_tracked")
        for relative in names:
            mapped = conversations.canonical_cwd(root, policy, str(top / relative))
            source_path = str(Path(mapped).relative_to(policy["sources"][source]["root"]))
            _validate(source_path)
            content = _read(root, policy, agent, source, top, relative)
            if content is None:
                raise ValueError("missing_file")
            if not files and selector is not None:
                claim = evidence_claims.capture(content, selector, expected)
            files.append({"path": relative, "source_path": source_path, "sha256": hashlib.sha256(content).hexdigest()})
        commit = _git(top, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
        # Keep the original byte order so identical legacy notes remain idempotent.
        ref = {"repo": repo, **files[0], "commit": commit}
        if claim:
            ref["claim"] = claim
        if test_result is not None:
            ref["test_result"] = test_result
        if len(files) > 1:
            ref["files"] = files[1:]
        raw = json.dumps(ref, ensure_ascii=False, separators=(",", ":"))
        if (not conversations._authorized_anchor(policy, source, agent, raw, "handoff")
                or conversations.load_policy(root) != policy):
            raise ValueError("invalid_reference")
        return raw
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        raise ValueError("unsupported_code_evidence") from None


def _renames(top, commit):
    """Only exact staged or committed renames are evidence of a move."""
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("invalid_revision")
    changes = _git(top, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--find-renames=100%",
                   "--name-status", "--diff-filter=R", "-z", commit, "--").split(b"\0")
    return {os.fsdecode(old): os.fsdecode(new) for status, old, new in zip(*[iter(changes)] * 3)
            if status == b"R100"}


def _state(content, file):
    if content is None:
        return "missing"
    return "unchanged" if hashlib.sha256(content).hexdigest() == file["sha256"] else "changed"


def _inspect(root, policy, agent, source, top, ref, *, explicit):
    files, renames = [], None
    limit = _MAX_BYTES if explicit else 256 * 1024
    for file in (ref, *ref.get("files", [])):
        path = file["path"]
        item = {"path": path, "state": "unknown"}
        content = None
        try:
            content = _read(root, policy, agent, source, top, path, limit=limit)
            if explicit and content is None:
                if renames is None:
                    renames = _renames(top, ref["commit"])
                if moved := renames.get(path):
                    content = _read(root, policy, agent, source, top, moved)
                    if content is not None:
                        item.update(state="moved", moved_to=moved, content=_state(content, file))
            if "moved_to" not in item:
                item["state"] = _state(content, file)
        except (OSError, subprocess.SubprocessError, _Unreadable):
            pass
        if not files and "claim" in ref:
            item["selector"] = ref["claim"]["selector"]
            item["claim"] = evidence_claims.verify(content, ref["claim"])
        files.append(item)
    if len(files) == 1:
        result = files[0].copy()
    else:
        states = {item["state"] for item in files}
        result = {"state": next(s for s in ("missing", "changed", "moved", "unknown", "unchanged") if s in states)}
        if "claim" in files[0]:
            result["claim"] = files[0]["claim"]
    if len(files) > 1 or not explicit:
        result["files"] = files
    if "test_result" in ref:
        result.update(test_source="reported",
                      test_result=ref["test_result"] if result["state"] == "unchanged" else "unknown")
    return result


def _authorized_check(root, agent, cwd, event_id, *, explicit):
    policy = conversations.load_policy(root)
    if not event_id:
        return {}
    try:
        source, top, repo = _location(root, policy, agent, cwd)
        with history_view.reader(root, agent, policy) as view:
            notes = view.search(project=source, event_id=event_id, visible_only=True)
            if not notes or not work_memory.explicit_note(notes[0]):
                return {}
            note = notes[0]
            parsed = work_memory.parse(note["text"], explicit=True)
            if not parsed or "Evidence" not in parsed[2]:
                return {}
            raw = parsed[2]["Evidence"]
            if not conversations._authorized_anchor(policy, source, note["source_agent"], raw, parsed[1]):
                return {}
            ref = json.loads(raw)
            if ref["repo"] != repo:
                return {}
            return _inspect(root, policy, agent, source, top, ref, explicit=explicit)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return {}


def check(root, *, agent, cwd, event_id):
    """Explicit CLI check. Only this variant asks Git for exact rename metadata."""
    result = _authorized_check(root, agent, cwd, event_id, explicit=True)
    if not result:
        return {"status": "denied"}
    return dict(result, status="ok", checked_at=datetime.now(timezone.utc).isoformat())


def assess(root, *, agent, cwd, record):
    """Re-read the authorized event by ID, never a path supplied by the caller."""
    if "\nEvidence: " not in record.get("text", "") or not record.get("event_id"):
        return {}
    return _authorized_check(root, agent, cwd, record["event_id"], explicit=False)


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
            checked[path] = _read(root, policy, agent, source, top, path, limit=256 * 1024)
        state = _state(checked[path], ref)
        row = {k: note[k] for k in ("event_id", "source_id", "source_agent", "session_id", "kind", "work", "text")}
        row["text"] = "\n".join(line for line in note["text"].splitlines() if not line.startswith("Evidence: "))
        row["path"] = path
        row["file_state"] = state
        if "claim" in ref:
            row["selector"] = ref["claim"]["selector"]
            row["claim"] = evidence_claims.verify(checked[path], ref["claim"])
            state += "/" + row["claim"]
        hint = ("Agam file evidence (quoted, advisory). Verify the decision or failure before reuse.\n"
                + json.dumps(row, ensure_ascii=False))
        if len(hint.encode()) > 1536:
            continue
        if recall_receipts.file_transition(root, policy, agent, source, session, note["event_id"], top, state):
            return hint if conversations.load_policy(root) == policy else ""
    return ""
