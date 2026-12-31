"""Which configured source a Git checkout belongs to, read from files only.

A linked worktree resolves to its main checkout, and a clone to the checkout its
``origin`` is listed for in ``identity.json``, beside the continuity policy::

    {"version": 1, "remotes": {"https://github.com/org/app": "/projects/app"}}

Every Git file here is untrusted: a directory can claim any parent repository, so a
worktree counts only when the repository names it too. Git itself is never run.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit


_MAX_POINTER_BYTES = 8192
_MAX_CONFIG_BYTES = 256 * 1024
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


class Checkout(NamedTuple):
    top: Path  # the checkout that holds .git
    git_dir: Path  # its own Git directory (index, HEAD)
    common_dir: Path  # the shared one (config, info/exclude)


def read_file(path, limit):
    """Bytes of a regular file, never through a symlink at the last component."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("git_not_regular")
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("git_file_too_large")
    return raw


def _pointer(path, prefix=""):
    """The one path a Git pointer file holds, resolved from the file's own directory."""
    text = os.fsdecode(read_file(path, _MAX_POINTER_BYTES)).rstrip("\r\n")
    if not text.startswith(prefix) or "\n" in text or "\x00" in text:
        raise ValueError("git_invalid_pointer")
    target = text[len(prefix):].strip()
    if not target:
        raise ValueError("git_invalid_pointer")
    return Path(os.path.realpath(path.parent / target))


def checkout(directory):
    """The checkout that contains ``directory``, or None when it is unsupported or unproven."""
    try:
        directory = Path(os.path.realpath(directory))
        top = next((item for item in (directory, *directory.parents) if os.path.lexists(item / ".git")), None)
        if top is None:
            return None
        marker = top / ".git"
        mode = os.lstat(marker).st_mode
        if stat.S_ISDIR(mode):
            return Checkout(top, marker, marker)
        git_dir = _pointer(marker, "gitdir:")
        common = git_dir.parent.parent
        # Submodules and --separate-git-dir have no entry that names the checkout back.
        if git_dir.parent.name != "worktrees" or _pointer(git_dir / "commondir") != common:
            return None
        # The .git file is only a claim; the repository's own entry must name this directory.
        if _pointer(git_dir / "gitdir") != marker:
            return None
        return Checkout(top, git_dir, common)
    except (OSError, ValueError):
        return None


def _within(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _source_path(policy, path):
    """``path``, a real path, spelled under the most specific source root that holds it, else None."""
    owners = {}
    for source in policy["sources"].values():
        real = os.path.realpath(source["root"])
        if _within(path, real):
            owners.setdefault(real, set()).add(source["root"])
    if not owners:
        return None
    real = max(owners, key=len)
    # Two roots that are one directory: nothing says which source is meant.
    if len(owners[real]) != 1:
        return None
    return os.path.normpath(os.path.join(next(iter(owners[real])), os.path.relpath(path, real)))


def _remote_key(url):
    """``host/path`` for a network remote, without user, password or default port, else None."""
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f]", url):
        return None
    if "://" in url:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        # A query or fragment is not part of a repository path and may carry a token.
        if parts.scheme.lower() not in _DEFAULT_PORTS or parts.query or parts.fragment:
            return None
        host, path = parts.hostname or "", parts.path
        if port and port != _DEFAULT_PORTS[parts.scheme.lower()]:
            host += f":{port}"
    else:
        match = re.fullmatch(r"(?:[^@/:]+@)?([^@/:]+):(?!/)(.+)", url)
        if not match:
            return None
        host, path = match[1].lower(), match[2]
    path = path.strip("/").removesuffix(".git")
    return f"{host}/{path}" if host and path else None


def _origin(common_dir):
    """Key of ``remote.origin.url``. Includes are not followed, and an escaped value is refused."""
    section, url = "", None
    for line in read_file(common_dir / "config", _MAX_CONFIG_BYTES).decode("utf-8").splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
            continue
        name, _, value = line.partition("=")
        if section == '[remote "origin"]' and name.strip().lower() == "url" and url is None:
            url = value.strip()
    return _remote_key(url) if url and not re.search(r'["\\#;]', url) else None


def _listed_checkout(root, key):
    # Imported here: conversations.py imports this module.
    if __package__:
        from . import conversations
    else:
        import conversations
    identity = conversations._read_json(conversations._path(root, "identity.json"), private=True)
    if (not isinstance(identity, dict) or set(identity) != {"version", "remotes"} or type(identity["version"]) is not int
            or identity["version"] != 1 or not isinstance(identity["remotes"], dict)):
        return None
    paths = {path for url, path in identity["remotes"].items() if _remote_key(url) == key}
    if len(paths) != 1:
        return None
    [path] = paths
    return os.path.realpath(path) if isinstance(path, str) and os.path.isabs(path) else None


def canonical_cwd(root, policy, cwd):
    """The matching path under a source root, or ``cwd`` unchanged."""
    try:
        if policy is None or not isinstance(cwd, str) or not os.path.isabs(cwd):
            return cwd
        real = os.path.realpath(cwd)
        # A directory inside a source already has its owner; identity never moves it to another one.
        if any(_within(os.path.normpath(cwd), source["root"]) or _within(real, os.path.realpath(source["root"]))
               for source in policy["sources"].values()):
            return cwd
        found = checkout(real)
        if found is None:
            return cwd
        inside = os.path.relpath(real, found.top)
        if found.git_dir != found.common_dir and found.common_dir.name == ".git":
            mapped = _source_path(policy, os.path.normpath(found.common_dir.parent / inside))
            if mapped is not None:
                return mapped
        key = _origin(found.common_dir)
        listed = _listed_checkout(root, key) if key else None
        mapped = _source_path(policy, os.path.normpath(os.path.join(listed, inside))) if listed else None
        return mapped or cwd
    except (OSError, ValueError, TypeError):
        return cwd
