"""Local, explicit settings. Transcript text never writes these files."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path

if __package__:
    from . import conversations as store, repo_identity, work_memory
else:
    import conversations as store
    import repo_identity
    import work_memory


SCOPES = ("session", "repository", "project", "machine", "global")


def _targets(root, policy, agent, cwd, session, project=None):
    if __package__:
        from .continuity import _project
    else:
        from continuity import _project
    config = policy["agents"].get(agent, {}) if policy else {}
    if not config.get("recall"):
        return {}
    profile = policy["profiles"][config["profile"]]
    if agent not in profile["readers"]:
        return {}
    place = store.canonical_cwd(root, policy, cwd)
    source, _ = _project(policy, agent, place, "")
    if not source or source not in profile["sources"] or (project and source != project):
        return {}
    basis = [source, policy["sources"][source]["root"]]
    targets = {"project": basis, "machine": os.uname().nodename, "global": "all"}
    if session:
        targets["session"] = [*basis, agent, store._digest(session)]
    repo = repo_identity.checkout(cwd)
    if repo:
        targets["repository"] = [*basis, store.canonical_cwd(root, policy, str(repo.top))]
    return targets


def _file(root, scope, target, *, create=False):
    return store._path(root, "preferences", store._digest([scope, target]) + ".json", create=create)


def _valid(value):
    return (isinstance(value, str) and value.strip() and len(value.encode()) <= 512
            and len(value.splitlines()) == 1 and all(ord(c) >= 32 for c in value))


def _load(path):
    if not path.exists():
        return {}
    values = store._read_json(path, limit=128 * 1024, private=True)
    if (not isinstance(values, dict) or len(values) > 32
            or any(not work_memory.WORK.fullmatch(key) or not _valid(text) for key, text in values.items())):
        raise ValueError("invalid_preferences")
    return values


def edit(root, *, agent, cwd, session, scope, key, text, remove):
    policy = store.load_policy(root)
    targets = _targets(root, policy, agent, cwd, session)
    if (scope not in targets or not policy["agents"][agent]["capture"]
            or agent not in policy["sources"][targets["project"][0]]["writers"]):
        return {"status": "denied"}
    if not work_memory.WORK.fullmatch(key) or (bool(text) if remove else not _valid(text)):
        return {"status": "invalid"}
    key = key.casefold()
    path = _file(root, scope, targets[scope], create=True)
    with open(store._path(root, "preferences", ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        values = _load(path)
        if remove:
            values.pop(key, None)
        else:
            values[key] = store.redact(text.strip())
            if len(values) > 32 or not _valid(values[key]):
                return {"status": "invalid"}
        descriptor, temp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(values, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            if store.load_policy(root) != policy:
                return {"status": "denied"}
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
    return {"status": "recorded", "key": key, "scope": scope, "removed": remove}


def effective(root, *, agent, cwd, session="", project=None, policy=None):
    if not (Path(root) / "preferences").exists():
        return []
    try:
        policy = policy or store.load_policy(root)
        targets = _targets(root, policy, agent, cwd, session, project)
        chosen = {}
        for scope in SCOPES:
            if scope not in targets:
                continue
            for key, text in _load(_file(root, scope, targets[scope])).items():
                if key in chosen:
                    chosen[key]["overrides"].append(scope)
                else:
                    chosen[key] = dict(kind="preference", key=key, text=store.redact(text),
                                       scope=scope, overrides=[], advisory=True)
        return list(chosen.values()) if store.load_policy(root) == policy else []
    except (ValueError, TypeError, OSError, RecursionError):
        return []
