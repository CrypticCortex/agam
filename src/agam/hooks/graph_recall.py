#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["rapidfuzz"]
# ///

"""
UserPromptSubmit hook: intelligent graph recall.

3-stage matching pipeline (precision-first):
  Stage 1: Exact word/phrase match against entity name cache (highest precision)
  Stage 2: SQLite FTS5 with BM25 column weighting (name 10x > description)
  Stage 3: RapidFuzz fuzzy match -- last resort, only if stages 1-2 found <2 matches

Session dedup: tracks what's already been injected this session.

Environment variables:
    AGAM_RECALL_AGENT   Explicit runtime contract: ``codex`` selects the
                        fail-closed scoped reader; ``claude`` selects Claude's
                        legacy single-graph reader. Missing defaults to Claude
                        for compatibility with already-installed hooks.
    AGAM_DATA_HOME       Agent-neutral Agam data root. Scoped policy,
                         activation, and stores are resolved beneath it.
    AGAM_KNOWLEDGE_SCOPES  Comma-separated vault IDs that narrow the grant.
    AGAM_KNOWLEDGE_PROFILE  Retired. Setting this disables scoped recall.
"""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import NamedTuple


DB_PATH = ""
NAMES_CACHE = CONCEPT_INDEX = IDF_INDEX = SYCOPHANCY_LOG = ""
AGAM_CONTEXT_TOOL = ""
SESSION_FILE = ""  # Set in main() after parsing session_id
_STATE_NAMESPACE = "inactive"
_SELECTED_STORE = None
_VERIFIED_BYTES = None
_LEGACY_ACTIVE = False
_MAX_STATE_BYTES = 1024 * 1024
_MAX_SIDECAR_BYTES = 5 * 1024 * 1024
# Late-bound seam retained for synthetic TOCTOU tests without importing Agam
# in Claude's copied standalone hook.
resolve_scope_db = None


class _ScopedStore(NamedTuple):
    scope: str
    database: Path
    root: Path
    sha256: str
    identity: tuple[int, int]
    root_identity: tuple[int, int]


def _recall_agent():
    return os.environ.get("AGAM_RECALL_AGENT", "claude").strip().lower()


def _is_codex_recall():
    return _recall_agent() == "codex"


def _configure_sidecars(directory):
    global NAMES_CACHE, CONCEPT_INDEX, IDF_INDEX, SYCOPHANCY_LOG
    NAMES_CACHE = os.path.join(directory, "entity-names.txt")
    CONCEPT_INDEX = os.path.join(directory, "concept-index.json")
    IDF_INDEX = os.path.join(directory, "idf-index.json")
    SYCOPHANCY_LOG = os.path.join(directory, "sycophancy-log.jsonl")


def _configure_legacy_paths():
    """Activate Claude's standalone single-graph runtime contract."""
    global DB_PATH, AGAM_CONTEXT_TOOL, _STATE_NAMESPACE
    global _SELECTED_STORE, _LEGACY_ACTIVE
    DB_PATH = os.environ.get(
        "AGAM_KG_PATH", os.path.expanduser("~/.agam/knowledge/graph.db")
    )
    _configure_sidecars(os.environ.get("AGAM_KG_DIR") or os.path.dirname(DB_PATH))
    AGAM_CONTEXT_TOOL = os.environ.get(
        "AGAM_CONTEXT_TOOL",
        os.path.expanduser("~/.agam/tools/agam/agam_context.py"),
    )
    _STATE_NAMESPACE = "claude-legacy"
    _SELECTED_STORE = None
    _LEGACY_ACTIVE = True


def _safe_component(value):
    return re.sub(r"[^A-Za-z0-9._-]", "_", value or "unknown")[:128]


def _state_directory_path():
    return Path(tempfile.gettempdir()) / f"agam-codex-state-{os.geteuid()}"


def _open_state_directory():
    """Open the current user's private state directory without following links."""
    if not all(
        hasattr(os, attribute)
        for attribute in ("O_CLOEXEC", "O_DIRECTORY", "O_NOFOLLOW")
    ):
        raise OSError("secure descriptor flags unavailable")

    directory = _state_directory_path()
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass

    directory_fd = os.open(
        directory,
        os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        info = os.fstat(directory_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise OSError("unsafe state directory")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(directory_fd, 0o700)
            info = os.fstat(directory_fd)
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("state directory is not private")
        return directory_fd
    except Exception:
        os.close(directory_fd)
        raise


def _state_path(prefix, session_id, suffix):
    session = session_id or f"fallback-{os.getppid()}"
    safe_session = _safe_component(session)[:64]
    namespace = _safe_component(_STATE_NAMESPACE)
    directory_fd = _open_state_directory()
    os.close(directory_fd)
    name = f"{_safe_component(prefix)}-{namespace}-{safe_session}.{_safe_component(suffix)}"
    if len(name) > 128 or session != safe_session or namespace != _STATE_NAMESPACE:
        # Preserve full identity for long version IDs and multi-store headers.
        key = hashlib.sha256(json.dumps([_STATE_NAMESPACE, session]).encode()).hexdigest()
        name = f"{_safe_component(prefix)}-{key}.{_safe_component(suffix)}"
    return str(_state_directory_path() / name)


def _state_entry_name(path):
    candidate = Path(path)
    if candidate.parent != _state_directory_path():
        raise OSError("state path is outside the private state directory")
    if not candidate.name or _safe_component(candidate.name) != candidate.name:
        raise OSError("invalid state filename")
    return candidate.name


def _read_state_bytes(path):
    """Read one owned regular state file through its private directory fd."""
    directory_fd = -1
    file_fd = -1
    try:
        directory_fd = _open_state_directory()
        name = _state_entry_name(path)
        file_fd = os.open(
            name,
            os.O_RDONLY
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=directory_fd,
        )
        before = os.fstat(file_fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_size > _MAX_STATE_BYTES
        ):
            return None
        chunks = []
        remaining = _MAX_STATE_BYTES + 1
        while remaining:
            chunk = os.read(file_fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(file_fd)
        if (
            (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or sum(len(chunk) for chunk in chunks) > _MAX_STATE_BYTES
        ):
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if directory_fd >= 0:
            os.close(directory_fd)


def _write_all(file_fd, data):
    view = memoryview(data)
    while view:
        written = os.write(file_fd, view)
        if written <= 0:
            raise OSError("short state write")
        view = view[written:]


def _write_state_bytes(path, data):
    """Atomically replace an owned regular state file; refuse links/special files."""
    if not isinstance(data, bytes) or len(data) > _MAX_STATE_BYTES:
        return False

    directory_fd = -1
    temporary_fd = -1
    temporary_name = ""
    try:
        directory_fd = _open_state_directory()
        name = _state_entry_name(path)
        try:
            existing = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and (
            not stat.S_ISREG(existing.st_mode)
            or existing.st_uid != os.geteuid()
        ):
            return False

        for _ in range(8):
            temporary_name = f".{name}.{secrets.token_hex(12)}.tmp"
            try:
                temporary_fd = os.open(
                    temporary_name,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_CLOEXEC
                    | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )
                break
            except FileExistsError:
                temporary_name = ""
        if temporary_fd < 0:
            return False

        _write_all(temporary_fd, data)
        os.fsync(temporary_fd)
        os.close(temporary_fd)
        temporary_fd = -1

        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if existing is None:
            if current is not None:
                return False
        elif current is None or (
            not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.geteuid()
            or (current.st_dev, current.st_ino)
            != (existing.st_dev, existing.st_ino)
        ):
            return False

        os.replace(
            temporary_name,
            name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        temporary_name = ""
        os.fsync(directory_fd)
        return True
    except OSError:
        return False
    finally:
        if temporary_fd >= 0:
            os.close(temporary_fd)
        if temporary_name and directory_fd >= 0:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except OSError:
                pass
        if directory_fd >= 0:
            os.close(directory_fd)


def _read_state_lines(path):
    data = _read_state_bytes(path)
    if data is None:
        return set()
    try:
        return {line.strip() for line in data.decode("utf-8").splitlines() if line.strip()}
    except UnicodeDecodeError:
        return set()


def _write_state_lines(path, values):
    data = "".join(f"{value}\n" for value in sorted(set(values))).encode("utf-8")
    return _write_state_bytes(path, data)


def _read_regular_file_bytes(path, *, maximum=_MAX_SIDECAR_BYTES):
    """Read a bounded regular file without following links or blocking on FIFOs."""
    if not all(
        hasattr(os, attribute)
        for attribute in ("O_CLOEXEC", "O_NOFOLLOW", "O_NONBLOCK")
    ):
        return None
    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            return None
        chunks = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        size = sum(len(chunk) for chunk in chunks)
        if (
            size > maximum
            or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _load_json_sidecar(path):
    raw = _read_regular_file_bytes(path)
    if raw is None:
        return {}
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _deserialize_verified(database_bytes):
    connection = sqlite3.connect(":memory:", timeout=2)
    try:
        if not hasattr(connection, "deserialize"):
            raise sqlite3.NotSupportedError("SQLite deserialize unavailable")
        connection.deserialize(database_bytes)
        connection.execute("PRAGMA query_only = ON")
        return connection
    except Exception:
        connection.close()
        raise


def _connect_db():
    """Open Claude's legacy graph or deserialize Codex's verified scope store."""
    if not _is_codex_recall():
        if not _LEGACY_ACTIVE or not DB_PATH:
            raise sqlite3.OperationalError("legacy graph is not configured")
        return sqlite3.connect(DB_PATH, timeout=2)

    store = _SELECTED_STORE
    if store is None:
        raise sqlite3.OperationalError("no verified scoped store selected")
    if not all(
        hasattr(os, attribute)
        for attribute in ("O_CLOEXEC", "O_DIRECTORY", "O_NOFOLLOW")
    ):
        raise sqlite3.NotSupportedError("secure descriptor flags unavailable")

    cache_key = (store.root, store.root_identity, store.identity, store.sha256)
    if _VERIFIED_BYTES is not None and cache_key in _VERIFIED_BYTES:
        return _deserialize_verified(_VERIFIED_BYTES[cache_key])

    root_fd = -1
    database_fd = -1
    try:
        root_fd = os.open(
            store.root,
            os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        root_stat = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or (root_stat.st_dev, root_stat.st_ino) != store.root_identity
        ):
            raise OSError("scoped store root identity changed")

        database_fd = os.open(
            "graph.db",
            os.O_RDONLY
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=root_fd,
        )
        before = os.fstat(database_fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or (before.st_dev, before.st_ino) != store.identity
        ):
            raise OSError("scoped database identity changed")

        digest = hashlib.sha256()
        chunks = []
        while chunk := os.read(database_fd, 1024 * 1024):
            digest.update(chunk)
            chunks.append(chunk)
        after = os.fstat(database_fd)
        if (
            (after.st_dev, after.st_ino) != store.identity
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or digest.hexdigest() != store.sha256
        ):
            raise OSError("scoped database changed after activation")
        database_bytes = b"".join(chunks)
    finally:
        if database_fd >= 0:
            os.close(database_fd)
        if root_fd >= 0:
            os.close(root_fd)

    if _VERIFIED_BYTES is not None:
        _VERIFIED_BYTES[cache_key] = database_bytes
    return _deserialize_verified(database_bytes)


def _resolve_scoped_stores():
    """Return (version, stores) only from the active fail-closed policy."""
    global resolve_scope_db
    if not _is_codex_recall():
        return "", ()

    # Keep the copied Claude hook package-independent. Codex explicitly pins
    # its mode and PYTHONPATH in hooks.json before reaching this import.
    from agam import paths
    from agam.knowledge_scopes import (
        load_active_manifest,
        resolve_effective_scopes,
        resolve_scope_db as packaged_resolve_scope_db,
    )
    if resolve_scope_db is None:
        resolve_scope_db = packaged_resolve_scope_db

    root = Path(
        os.environ.get("AGAM_KNOWLEDGE_SCOPE_ROOT", str(paths.scopes_dir()))
    )
    config = Path(
        os.environ.get("AGAM_KNOWLEDGE_CONFIG", str(root / "config.json"))
    )
    active = Path(
        os.environ.get("AGAM_ACTIVE_MANIFEST", str(root / "active.json"))
    )
    scopes = resolve_effective_scopes(
        _recall_agent(),
        config_path=config,
        active_path=active,
        scope_root=root,
    )
    if not scopes:
        return "", ()
    manifest = load_active_manifest(active, scope_root=root)
    if manifest is None:
        return "", ()
    try:
        resolved_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return "", ()
    stores = []
    for scope in scopes:
        expected_root = resolved_root / scope / manifest["version"]
        expected_database = expected_root / "graph.db"
        try:
            root_before = os.stat(expected_root, follow_symlinks=False)
            database_before = os.stat(
                expected_database, follow_symlinks=False
            )
        except OSError:
            return "", ()
        database = resolve_scope_db(
            scope, manifest, active, scope_root=root
        )
        if database is None:
            return "", ()
        entry = manifest["stores"].get(scope)
        try:
            root_after = os.stat(expected_root, follow_symlinks=False)
            database_after = os.stat(database, follow_symlinks=False)
        except OSError:
            return "", ()
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("sha256"), str)
            or not stat.S_ISDIR(root_before.st_mode)
            or not stat.S_ISREG(database_before.st_mode)
            or database != expected_database
            or (root_before.st_dev, root_before.st_ino)
            != (root_after.st_dev, root_after.st_ino)
            or (database_before.st_dev, database_before.st_ino)
            != (database_after.st_dev, database_after.st_ino)
        ):
            return "", ()
        stores.append(
            _ScopedStore(
                scope=scope,
                database=database,
                root=expected_root,
                sha256=entry["sha256"],
                identity=(database_before.st_dev, database_before.st_ino),
                root_identity=(root_before.st_dev, root_before.st_ino),
            )
        )
    return manifest["version"], tuple(stores)


def _select_store(version, store):
    global DB_PATH, _STATE_NAMESPACE, _SELECTED_STORE
    _SELECTED_STORE = store
    DB_PATH = str(store.database)
    _configure_sidecars(store.root)
    _STATE_NAMESPACE = f"{version}-{store.scope}"

# IDF threshold: terms appearing in too many entities are poor discriminators.
# IDF < 3.0 means the term appears in ~27+ of 525 entities (e.g., claude=41, skill=45).
# IDF >= 3.0 means the term is specific enough to be a useful signal.
IDF_THRESHOLD_CONCEPT = 3.0   # For concept index expansion
IDF_THRESHOLD_FTS = 3.0       # For FTS5 search terms

def should_skip(message):
    return bool(re.fullmatch(r"\s*(?:(?:yes|no|ok|sure|thanks|yeah|nah|nope|yep|cool|done|lgtm)[.!]?|\d+)?\s*", message, re.IGNORECASE))


def _pack_records(records, limit=2048):
    """Pack complete blocks, carrying the identity of every displayed statement."""
    notice = "[Agam: complete records omitted to stay within the context budget.]"
    room = max(0, limit - len(notice.encode("utf-8")) - 1)
    delivered = []
    lines, used, omitted = [], 0, False
    for line, items in records:
        size = len(line.encode("utf-8")) + 1
        if used + size <= room:
            lines.append(line)
            used += size
            delivered.extend(items)
        else:
            omitted = True
    if omitted and len(notice.encode("utf-8")) <= limit:
        lines.append(notice)
    return "\n".join(lines), delivered


def _bounded_context(text, limit=2048):
    return _pack_records(((line, ()) for line in text.splitlines()), limit)[0]


# 4 full entity lines (4 * 401 bytes) plus the header and "Matched:" lines fit
# the 1980 bytes _bounded_context leaves after its omission notice.
_ENTITY_LINE_BYTES = 400


def _entity_line(item):
    """Format one entity line, shortening a long description so the line is kept."""
    prefix = f"  {item['name']} [{item['type']}]: "
    text = item["desc"] or "(no description)"
    quoted = json.dumps(text, ensure_ascii=True)
    room = _ENTITY_LINE_BYTES - len(prefix.encode("utf-8"))
    if len(quoted) > room:
        kept, size = 0, len('"..."')
        for char in text:
            size += len(json.dumps(char, ensure_ascii=True)) - 2
            if size > room:
                break
            kept += 1
        quoted = json.dumps(text[:kept] + "...", ensure_ascii=True)
    return prefix + quoted


# Claude Code caps hook additionalContext at 10,000 characters.
_HOOK_CONTEXT_CHARS = 10000


def _claude_context(boot_context, recall="", correction=""):
    """Join Claude's parts: only recall gets the recall budget, boot bounds itself."""
    separator, marker = "\n\n---\n\n", "\n[...truncated]"
    parts = [correction] if correction else []
    if boot_context:
        identity = "IDENTITY CONTEXT (session start):\n" + boot_context
        others = [part for part in (correction, recall) if part]
        room = _HOOK_CONTEXT_CHARS - sum(len(part) + len(separator) for part in others)
        if len(identity) > room:
            identity = identity[:max(0, room - len(marker))] + marker
        parts.append(identity)
    if recall:
        parts.append(recall)
    return separator.join(parts)[:_HOOK_CONTEXT_CHARS]


def load_entity_names():
    """Load names under the active agent's recall contract."""
    if not _is_codex_recall():
        if not _LEGACY_ACTIVE:
            return set()
        raw = _read_regular_file_bytes(NAMES_CACHE)
        if raw is None:
            return set()
        try:
            return {
                line.strip()
                for line in raw.decode("utf-8").splitlines()
                if line.strip()
            }
        except UnicodeDecodeError:
            return set()
    if not DB_PATH:
        return set()
    try:
        connection = _connect_db()
        vault_prefix = _selected_vault_prefix()
        rows = connection.execute(
            "SELECT LOWER(name) FROM entities "
            "WHERE description LIKE ? OR substr(description, 1, 9) = '[GENERAL]' "
            "ORDER BY LOWER(name), id",
            (f"{vault_prefix}%",),
        ).fetchall()
        connection.close()
        return {row[0] for row in rows if row[0]}
    except (OSError, sqlite3.Error):
        return set()


def load_idf_index():
    """Load precomputed IDF scores: term -> float.
    High IDF = rare/specific term (good signal). Low IDF = common term (noise)."""
    return _load_json_sidecar(IDF_INDEX)


def load_concept_index():
    """Load concept-index.json: concept_term -> [entity_names].
    Built by build-concept-index.py. Returns empty dict if not found."""
    return _load_json_sidecar(CONCEPT_INDEX)


def _revision(item):
    """One revision per name and store. Do not persist the wording itself."""
    key = hashlib.sha256(item["name"].encode()).hexdigest()
    body = json.dumps([item["type"], item["desc"], item.get("conflicts")])
    return key + ":" + hashlib.sha256(body.encode()).hexdigest()


def get_session_seen():
    return _read_state_lines(SESSION_FILE) if SESSION_FILE else set()


def mark_session_seen(revisions, *, path=None):
    """Replace the previous revision so a later A -> B -> A is shown again."""
    path = path or SESSION_FILE
    if path:
        updated = {line.partition(":")[0] for line in revisions}
        kept = {line for line in _read_state_lines(path)
                if ":" in line and line.partition(":")[0] not in updated}
        _write_state_lines(path, kept | set(revisions))


def _database_configured():
    if _is_codex_recall():
        return _SELECTED_STORE is not None
    return _LEGACY_ACTIVE and bool(DB_PATH)


def _selected_vault_prefix():
    if _SELECTED_STORE is None:
        return "[VAULT:unselected]"
    return f"[VAULT:{_SELECTED_STORE.scope}]"


def _general_clause(column="description"):
    if not _is_codex_recall():
        return ""
    prefix = _selected_vault_prefix()
    return (
        f"AND (substr({column}, 1, {len(prefix)}) = '{prefix}' "
        f"OR substr({column}, 1, 9) = '[GENERAL]')"
    )


def _description_visible(value):
    if not _is_codex_recall():
        return True
    return isinstance(value, str) and (
        value.startswith(_selected_vault_prefix())
        or value.startswith("[GENERAL]")
    )


def _identifiers(text):
    """Split code identifiers as the standalone graph writer does."""
    text = re.sub(r"([a-z])([A-Z])", r"\1-\2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", text)
    return re.findall(r"[\w./-]+", text.lower().replace("_", "-"))


def _explicit_vocabulary(db, tokens, names, ignored):
    """Consult only explicit aliases and code references in this store."""
    # The key index keeps unrelated properties out of the lookup. Limit both
    # candidate count and input size even if the store contains oversized JSON.
    rows = db.execute(
        f"""SELECT e.name,e.type,p.value FROM properties p JOIN entities e ON p.entity_id=e.id
            WHERE p.key IN ('alias','aliases','symbol','identifier','file','path')
              AND length(p.value) BETWEEN 2 AND 2048
              {_general_clause('e.description')} {_current_entity('e')}
            ORDER BY p.key,p.entity_id LIMIT 1024"""
    )
    phrase = " " + " ".join(tokens) + " "
    matched = {}
    for name, kind, value in rows:
        if name.lower() not in names or not isinstance(value, str):
            continue
        if value.lstrip().startswith("["):
            try:
                variants = json.loads(value)
            except (ValueError, RecursionError):
                continue
        else:
            variants = [value]
        for variant in variants:
            if not isinstance(variant, str):
                continue
            normalized = " ".join(_identifiers(variant))
            if len(normalized) >= 2 and normalized not in ignored and f" {normalized} " in phrase:
                matched[name.lower()] = kind
                break
    return matched


def _intent_order(message):
    """Prefer the evidence requested by the task within the existing output cap."""
    words = set(re.findall("[a-z]+", message.lower()))
    if words & {"debug", "debugging", "error", "failure", "failed", "crash", "broken", "fix"}:
        return ("incident", "bug", "failure", "lesson")
    if words & {"test", "tests", "testing", "pytest", "verify", "coverage"}:
        return ("test", "suite", "file", "failure")
    if words & {"why", "rationale", "decision", "decided", "ditch", "chose", "choose", "rejected"}:
        return ("decision", "rationale", "tradeoff")
    if words & {"doc", "docs", "document", "documentation", "readme"}:
        return ("doc", "documentation", "file")
    if words & {"review", "change", "edit", "modify", "refactor", "impact", "dependencies"}:
        return ("file", "test", "decision", "doc", "documentation")
    return ()


def match_entities_3stage(message, entity_names):
    """3-stage entity matching: exact -> concept index -> FTS5 BM25 -> fuzzy.

    Returns ORDERED list of matched entity names (best first). Stages are
    additive but fuzzy only fires when earlier stages found <2 matches.
    """
    query = re.sub(r"[^a-zA-Z0-9\s-]", " ", message.lower()).strip()
    word_list = re.findall(r"[a-zA-Z][a-zA-Z0-9_.-]{2,}", query)
    words = set(word_list)

    # Stopwords: common English words that inflate BM25 scores when they
    # appear in entity names (e.g., "done" in "define-done-upfront").
    # Curated for Agam's graph, not a generic NLP list.
    STOPWORDS = {
        "the", "and", "for", "are", "but", "not", "you", "all", "any",
        "can", "her", "was", "one", "our", "out", "has", "have", "had",
        "been", "from", "this", "that", "they", "them", "then", "than",
        "what", "when", "where", "which", "who", "how", "why",
        "will", "with", "would", "could", "should", "does", "done",
        "make", "made", "just", "also", "into", "over", "such", "take",
        "only", "come", "some", "very", "work", "each", "like", "more",
        "about", "after", "being", "before", "between", "both", "here",
        "there", "these", "those", "under", "first", "still", "every",
        "need", "want", "tell", "show", "give", "keep", "lets", "look",
    }
    # Content words stay: "voice", "axios", "deploy", "build", etc.
    content_words = words - STOPWORDS

    # Load all entity type names from graph -- taxonomic vocabulary used to
    # suppress single-term matches on type names (product, service, pattern, etc.)
    identifiers = [part.strip(".") for part in _identifiers(message)]
    aliases = {}
    all_type_names = set()
    if _database_configured():
        try:
            with closing(_connect_db()) as db:
                for row in db.execute(
                    "SELECT DISTINCT type FROM entities "
                    f"WHERE type IS NOT NULL {_general_clause()}"
                ):
                    if row[0]:
                        all_type_names.add(row[0].lower())
                aliases = _explicit_vocabulary(db, identifiers, entity_names, STOPWORDS | all_type_names)
        except (OSError, ValueError, sqlite3.Error):
            pass

    # Generic qualifiers and type names are useful in combination, but are
    # too weak on their own, especially in small graphs without reliable IDF.
    weak_terms = all_type_names | {
        "location", "version", "default", "setting", "settings", "value",
        "limit", "limits", "config", "configuration", "status", "details",
    }

    def relevant_name(name, terms):
        matched = set(re.findall(r"[a-zA-Z]{3,}", name.lower())) & terms
        return len(matched) >= 2 or bool(matched - weak_terms)

    # --- Stage 1: Exact match (word intersection + hyphen-normalized) ---
    # Direct match: message words vs entity names
    exact = entity_names & (words | {part for part in identifiers if len(part) >= 3})

    # Also match hyphen-joined words: "voice fnol" -> "voice-fnol-poc"
    # Build all 2-3 word hyphen combos from message words
    for i in range(len(word_list)):
        for j in range(i + 2, min(i + 4, len(word_list) + 1)):
            combo = "-".join(word_list[i:j])
            if combo in entity_names:
                exact.add(combo)

    # --- Stage 1.5: Concept index expansion ---
    # O(1) lookup: message words -> related entities via prebuilt concept map.
    # Catches cases like "dependency security" -> axios-supply-chain-attack
    # where no entity NAME matches but concept TERMS do.
    # Scoring: rank by hit count (more matching terms = more relevant).
    # Cap at 6 to prevent noisy single-term matches from flooding results.
    concept_idx = load_concept_index()
    idf_scores = load_idf_index()
    concept_ranked = []
    if concept_idx:
        # IDF-based filtering replaces manual stopword lists.
        # Terms with low IDF (appearing in many entities) are poor discriminators.
        # Only keep terms with IDF >= threshold (specific enough to be useful).
        if idf_scores:
            concept_words = {
                w for w in content_words
                if idf_scores.get(w, 6.0) >= IDF_THRESHOLD_CONCEPT
            }
        else:
            # Fallback: minimal stopwords if IDF index not available
            concept_words = content_words - {
                "project", "feature", "agent", "skill", "lesson",
                "decision", "service", "tool", "claude", "pattern",
            }

        # Count how many message words map to each entity
        # Try basic stemming: if "incidents" misses, try "incident" (strip s/es/ed/ing)
        entity_hits = {}  # entity_name -> set of matching concept terms
        for word in concept_words:
            variants = [word]
            if word.endswith("ies"):
                variants.append(word[:-3] + "y")
            elif word.endswith("es"):
                variants.append(word[:-2])
            elif word.endswith("s") and not word.endswith("ss"):
                variants.append(word[:-1])
            if word.endswith("ing") and len(word) > 5:
                variants.append(word[:-3])
            if word.endswith("ed") and len(word) > 4:
                variants.append(word[:-2])

            for variant in variants:
                # Skip if stemmed form has low IDF (too common to be useful)
                if variant != word and idf_scores.get(variant, 6.0) < IDF_THRESHOLD_CONCEPT:
                    continue
                if variant in concept_idx:
                    for ename in concept_idx[variant]:
                        if ename in entity_names:
                            entity_hits.setdefault(ename, set()).add(word)

        # Score: multi-term matches get priority, type matches get 2x weight
        # Look up entity types for type-match boost
        entity_types = {}
        if entity_hits and _database_configured():
            try:
                with closing(_connect_db()) as db:
                    names = list(entity_hits)
                    for start in range(0, len(names), 400):
                        batch = names[start:start + 400]
                        params = ",".join("?" for _ in batch)
                        rows = db.execute(
                            f"SELECT name,type FROM entities WHERE name COLLATE NOCASE IN ({params}) "
                            f"{_general_clause()}", batch,
                        )
                        entity_types.update((name.lower(), kind.lower()) for name, kind in rows if kind)
            except (OSError, ValueError, sqlite3.Error):
                pass

        ranked = []
        for ename, terms in entity_hits.items():
            # Type match boost: if a message word matches the entity's type, +2 hits
            # This ensures entities OF the requested type outrank entities that
            # merely MENTION the type in their description.
            etype = entity_types.get(ename, "")
            type_boost = 0
            for t in terms:
                # Check if this term matched via entity type (stem comparison)
                if etype and (t == etype or t.rstrip("s") == etype or t.rstrip("es") == etype):
                    type_boost += 2

            # Multi-term requires actual DISTINCT content words, not type boost alone.
            # "product" matching type="product" is a single-word match even with boost.
            actual_term_count = len(terms)
            is_multi = actual_term_count >= 2
            effective_hits = actual_term_count + type_boost  # boost for ranking only
            if is_multi:
                ranked.append((ename, effective_hits, True))
            elif any(len(t) >= 6 for t in terms) and relevant_name(ename, terms):
                ranked.append((ename, len(terms), False))

        # Secondary relevance: count how many EXACT query words appear in entity name
        # Intentionally no stemming here -- stemming causes type-derived words
        # (e.g., "incident" from "incidents") to give all incident entities
        # identical relevance, drowning out the truly relevant match.
        def name_relevance(ename):
            name_parts = set(re.findall(r"[a-zA-Z]{3,}", ename.lower()))
            return len(name_parts & content_words)

        # Sort: multi-term first, then by hit count desc, then name relevance
        ranked.sort(
            key=lambda x: (-int(x[2]), -x[1], -name_relevance(x[0]), x[0])
        )

        # If we have multi-term matches, suppress noisy single-term ones
        multi_count = sum(1 for _, _, is_multi in ranked if is_multi)
        if multi_count >= 2:
            # Keep only multi-term matches (high confidence), already sorted
            concept_ranked = [ename for ename, _, is_multi in ranked if is_multi][:5]
        else:
            # Allow single-term matches but cap at 4
            concept_ranked = [ename for ename, _, _ in ranked[:4]]

    # Build ordered result: exact matches first (sorted by name relevance),
    # then concept matches in ranked order, deduped
    def rank_exact(name):
        """Exact matches ranked by how many query words appear in name."""
        parts = set(re.findall(r"[a-zA-Z]{3,}", name.lower()))
        return (-len(parts & content_words), name)

    exact_ordered = sorted(exact, key=rank_exact)
    intent = _intent_order(message)
    preference = {kind: rank for rank, kind in enumerate(intent)}
    alias_ordered = sorted(aliases, key=lambda name: (preference.get(aliases[name], len(intent)), name))
    seen_names = set()
    ordered = []
    for name in exact_ordered + alias_ordered + concept_ranked:
        if name not in seen_names:
            seen_names.add(name)
            ordered.append(name)

    if len(ordered) >= 3:
        return ordered

    # --- Stage 2: FTS5 BM25 ranked search ---
    fts_matches = []
    if _database_configured():
        try:
            conn = _connect_db()

            # Build FTS5 query: prefix-match each content word 5+ chars
            # IDF-based filtering: only use terms specific enough to discriminate
            fts_terms = [
                f'"{w}"*' for w in sorted(content_words)
                if len(w) >= 5 and idf_scores.get(w, 6.0) >= IDF_THRESHOLD_FTS
            ]
            if fts_terms:
                fts_query = " OR ".join(fts_terms)
                # Column weights: name=10.0, type=0.1, description=1.0
                # BM25 returns negative scores (more negative = more relevant)
                cursor = conn.execute(
                    f"""SELECT name, bm25(entities_fts, 10.0, 0.1, 1.0) as score, type, description
                       FROM entities_fts
                       WHERE entities_fts MATCH ?
                       {_general_clause()}
                       ORDER BY score, name
                       LIMIT 10""",
                    (fts_query,)
                )
                rows = cursor.fetchall()

                if rows:
                    # Keep entities scoring within 60% of best match
                    best_score = rows[0][1]
                    # A decision may only name the rejected option in its body.
                    # Require the whole requested subject, never a prefix hit.
                    subject = content_words - weak_terms - {
                        "did", "ditch", "ditched", "drop", "dropped", "replace", "replaced",
                        "choose", "chose", "reject", "rejected", "decision", "rationale",
                    }
                    for name, score, kind, description in rows[:5]:  # cap at 5
                        ratio = score / best_score if best_score != 0 else 0
                        if ratio < 0.6:
                            continue
                        alternative = (
                            intent[:1] == ("decision",) and kind == "decision"
                            and any(len(term) >= 5 for term in subject)
                            and subject.issubset(re.findall(r"[\w-]+", (description or "").lower()))
                        )
                        if relevant_name(name, content_words) or alternative:
                            fts_matches.append(name.lower())

            conn.close()
        except Exception:
            pass

    # Add FTS matches after concept matches (deduped)
    for name in fts_matches:
        if name not in seen_names:
            seen_names.add(name)
            ordered.append(name)

    if len(ordered) >= 2:
        return ordered

    # --- Stage 3: RapidFuzz (last resort, tightened thresholds) ---
    # Only fires when stages 1-2 found <2 matches
    try:
        from rapidfuzz import fuzz, process
    except ImportError:
        return ordered

    entity_list = sorted(entity_names)
    # Full query match with high threshold
    matches = process.extract(
        query,
        entity_list,
        scorer=fuzz.token_set_ratio,
        limit=3,
        score_cutoff=80,
    )

    # Per-word match: only long words (6+ chars), high cutoff (95)
    for word in sorted(words):
        if len(word) >= 6:
            word_matches = process.extract(
                word,
                entity_list,
                scorer=fuzz.partial_ratio,
                limit=2,
                score_cutoff=95,
            )
            matches.extend(word_matches)

    for name, _, _ in matches:
        if name not in seen_names:
            if not relevant_name(name, content_words):
                continue
            seen_names.add(name)
            ordered.append(name)

    return ordered


def is_question(message):
    """Check if message is a question."""
    return "?" in message or re.match(r"^\s*(what|who|where|when|why|how|which|does|is|are|can|did|do|has|have|will|should|could|would)\s", message, re.IGNORECASE)


# Edges with no recorded sources predate tracking or were added manually.
# Only hide a tracked relationship when every source was withdrawn.
_SUPPORTED_EDGE = """AND (NOT EXISTS (SELECT 1 FROM relationship_sources WHERE relationship_id=r.id)
                          OR EXISTS (SELECT 1 FROM relationship_sources
                                     WHERE relationship_id=r.id AND withdrawn_at IS NULL))"""


def _hub_names():
    configured = os.environ.get("AGAM_HUB_ENTITIES", "").strip()
    if configured:
        return {name.strip() for name in configured.split(",") if name.strip()}
    return {os.environ.get("AGAM_USER_ENTITY", "User").strip(), "Claude-Code"}


def _current_entity(alias, *, allow_history=True):
    """Resolve status with the unique (entity_id, key) index, including on edges."""
    if allow_history and os.environ.get("AGAM_INCLUDE_OBSOLETE", "").strip() == "1":
        return ""
    return f"""AND NOT EXISTS (
        SELECT 1 FROM properties status
        WHERE status.entity_id = {alias}.id
          AND status.key = 'status' AND status.value = 'obsolete'
    )"""


def _include_conflicts(conn, item, entity_id):
    """Quote each agent's latest distinct statement only in the private graph."""
    claims = conn.execute(
        """SELECT w.agent, w.description FROM fact_wordings w
           WHERE w.seq IN (
               SELECT max(seq) FROM fact_wordings JOIN fact_sources
               USING(entity_id,agent,session_id)
               WHERE entity_id=? AND withdrawn_at IS NULL GROUP BY agent
           ) ORDER BY w.seq DESC""", (entity_id,),
    ).fetchall()
    if not claims or claims[0][0] == "pre-tracking" or claims[0][1] != item["desc"]:
        return  # A manual edit takes precedence.
    variants = {item["desc"]: claims[0][0]}
    for agent, text in claims[1:]:
        if agent != "pre-tracking" and text:
            variants.setdefault(text, agent)
    if len(variants) > 1:
        item["conflicts"] = [(agent, text) for text, agent in variants.items()]


def search_graph(matched_names, *, seen=(), question=False, intent=()):
    """Read only the top matches and their immediate neighbors in one snapshot."""
    if not DB_PATH or not matched_names:
        return [], [], [], []

    conn = None
    try:
        conn = _connect_db()
        conn.execute("BEGIN")
        private = set() if _is_codex_recall() else {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('fact_wordings','relationship_sources')"
        )}
        results, repeats = [], []
        ids = {}
        # name uses COLLATE NOCASE. Wrapping it in LOWER defeats its index.
        lookup = f"""SELECT e.id, e.name, e.type, e.description FROM entities e
                     WHERE e.name = ? COLLATE NOCASE
                     {_general_clause('e.description')} {_current_entity('e')}"""
        for name in matched_names:
            row = conn.execute(lookup, (name,)).fetchone()
            if row and row[1] not in ids and _description_visible(row[3]):
                ids[row[1]] = row[0]
                item = {"name": row[1], "type": row[2], "desc": row[3]}
                if "fact_wordings" in private:
                    _include_conflicts(conn, item, row[0])
                if seen and _revision(item) in seen:
                    if question and len(repeats) < 4:
                        repeats.append(item)
                    continue
                results.append(item)
                if len(results) == 5:
                    break

        results = results or repeats
        if not results:
            return [], [], [], []
        ids = {item["name"]: ids[item["name"]] for item in results}

        # Hide high-degree sources such as the active user in one-hop results.
        hubs = _hub_names()
        hub_params = sorted(hubs)
        hub_placeholders = ",".join("?" for _ in hub_params)

        # Fetch a bounded neighborhood, then rank *before* cutting down to the
        # four quoted neighbors and six edges that fit the recall packet.
        default = ("incident", "decision", "lesson", "bug", "pattern", "feature", "tool", "service")
        priority = list(dict.fromkeys((*intent, *default)))
        ranks = {kind: index for index, kind in enumerate(priority)}
        edges = {}
        connected_names = {}
        support = _SUPPORTED_EDGE if "relationship_sources" in private else ""
        for name, entity_id in ids.items():
            cursor = conn.execute(
                f"""SELECT src.name, r.relation, tgt.name, r.weight, src.type, tgt.type, r.id
                   FROM relationships r
                   JOIN entities src ON r.source_id = src.id
                   JOIN entities tgt ON r.target_id = tgt.id
                   WHERE (r.source_id = ? OR r.target_id = ?)
                   {support}
                   {_current_entity('src')}
                   {_current_entity('tgt')}
                   AND src.name NOT IN ({hub_placeholders})
                   {_general_clause('src.description')}
                   {_general_clause('tgt.description')}
                   ORDER BY r.id
                   LIMIT ?""",
                (entity_id, entity_id, *hub_params, 48 if intent else 6)
            )
            for src, relation, tgt, weight, src_type, tgt_type, edge_id in cursor:
                other, kind = (tgt, tgt_type) if src == name else (src, src_type)
                rank = ranks.get(kind, len(ranks))
                conf = f" [{weight}]" if weight != 1.0 else ""
                edges[edge_id] = (rank if intent else 0, f"{src} --[{relation}]--> {tgt}{conf}")
                if other not in ids and other not in hubs and kind not in ("user", "company", "belief", "strategy"):
                    connected_names[other] = (rank, other.casefold())
        rels = [line for _, line in sorted(edges.values(), key=lambda pair: pair[0])]

        connected = []
        for name in sorted(connected_names, key=connected_names.get)[:4]:
            row = conn.execute(lookup, (name,)).fetchone()
            if row and _description_visible(row[3]):
                item = {"name": row[1], "type": row[2], "desc": row[3]}
                if "fact_wordings" in private:
                    _include_conflicts(conn, item, row[0])
                connected.append(item)

        props = []
        for entity in results[:4]:
            if len(props) >= 6:
                break
            name = entity["name"]
            for key, value in conn.execute(
                "SELECT key, value FROM properties WHERE entity_id=? ORDER BY id LIMIT 3",
                (ids[name],),
            ):
                props.append(f"{name}.{key} = {(value or '')[:150]}")

        return results[:4], rels[:6], props[:6], connected[:4]
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return [], [], [], []
    finally:
        if conn is not None:
            conn.close()


def cleanup_stale_tmp():
    """Remove stale regular files only from the private Codex state directory."""
    import time

    cutoff = time.time() - 86400
    directory_fd = -1
    try:
        directory_fd = _open_state_directory()
        for name in os.listdir(directory_fd):
            try:
                info = os.stat(
                    name, dir_fd=directory_fd, follow_symlinks=False
                )
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(name, dir_fd=directory_fd)
            except OSError:
                pass
    except OSError:
        pass
    finally:
        if directory_fd >= 0:
            os.close(directory_fd)


def get_sycophancy_correction(session_id=""):
    """Return Claude's one-shot correction; Codex capture stays disabled."""
    if _is_codex_recall():
        return ""
    safe_id = _safe_component(session_id or f"fallback-{os.getppid()}")[:64]
    syc_file = os.path.join(tempfile.gettempdir(), f"sycophancy-{safe_id}.json")
    try:
        with open(syc_file) as handle:
            data = json.load(handle)
        os.unlink(syc_file)
        if data.get("detected"):
            patterns = ", ".join(data.get("patterns", [])[:2])
            return (
                "CORRECTION: Your previous response was flagged sycophantic. "
                f"Pattern: {patterns}. Do NOT open with praise or agreement. "
                "Lead with substance."
            )
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return ""


def get_sycophancy_blacklist():
    """Load recent sycophantic phrases for session-start injection."""
    log_path = SYCOPHANCY_LOG
    if not os.path.exists(log_path):
        return ""
    try:
        with open(log_path) as f:
            entries = [json.loads(line) for line in f if line.strip()]
        if not entries:
            return ""
        # Dedupe phrases, take last 20
        phrases = list(dict.fromkeys(e["phrase"] for e in entries[-50:]))[-20:]
        lines = ["ANTI-SYCOPHANCY (auto-learned from past sessions):"]
        lines.append("Do NOT open responses with these or similar phrases:")
        for p in phrases:
            lines.append(f'  - "{p}"')
        lines.append("Lead with substance. Skip praise. Be direct.")
        return "\n".join(lines)
    except (json.JSONDecodeError, OSError):
        return ""


def get_header_and_mark(session_id):
    """Return true on the first recall in this session and record the header."""
    flag = _state_path("graph-recall-header", session_id, "flag")
    if _read_state_bytes(flag) is not None:
        return False

    directory_fd = -1
    marker_fd = -1
    try:
        directory_fd = _open_state_directory()
        name = _state_entry_name(flag)
        marker_fd = os.open(
            name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_CLOEXEC
            | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        _write_all(marker_fd, b"1")
        os.fsync(marker_fd)
    except OSError:
        # Unsafe pre-existing entries are ignored, not followed or replaced.
        pass
    finally:
        if marker_fd >= 0:
            os.close(marker_fd)
        if directory_fd >= 0:
            os.close(directory_fd)
    return True


def get_boot_context(session_id):
    """Run Claude boot context once; Codex boot remains disabled by policy."""
    if _is_codex_recall():
        return ""
    import subprocess

    flag = _state_path("agam-boot", session_id, "flag")
    if _read_state_bytes(flag) is not None:
        return ""
    if not _write_state_bytes(flag, b"1") or not os.path.exists(AGAM_CONTEXT_TOOL):
        return ""
    try:
        result = subprocess.run(
            [sys.executable, AGAM_CONTEXT_TOOL, "boot"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return ""
    boot = result.stdout.strip() if result.returncode == 0 else ""
    blacklist = get_sycophancy_blacklist()
    return "\n\n".join(part for part in (boot, blacklist) if part)


class _Activation(NamedTuple):
    text: str
    items: list


def check_lesson_triggers_in_message(message, session_id=""):
    """Check the verified scoped database for matching lesson triggers."""
    seen_file = _state_path("lesson-seen", session_id, "txt")

    try:
        with closing(_connect_db()) as conn:
            rows = conn.execute(f"""
                SELECT e.name, e.description, p.key, p.value
                FROM entities e
                JOIN properties p ON e.id = p.entity_id
                WHERE e.type = 'lesson' AND p.key IN ('trigger-tool', 'trigger-error', 'severity')
                {_general_clause('e.description')}
                {_current_entity('e')}
            """).fetchall()
    except Exception:
        return None

    text = message.lower()
    severity = {}
    hits = {"trigger-tool": {}, "trigger-error": {}}
    for name, desc, key, value in rows:
        if key == "severity":
            severity[name] = value
            continue
        try:
            for pattern in json.loads(value):
                pattern = pattern.lower()
                if pattern in text:
                    hits[key][name] = (desc, pattern)
                    break
        except (ValueError, TypeError, AttributeError):
            continue

    matched = hits["trigger-tool"]
    for name, hit in hits["trigger-error"].items():
        matched.setdefault(name, hit)
    if not matched:
        return None
    seen = _read_state_lines(seen_file)
    order = {"high": 0, "medium": 1, "low": 2}
    items = {name: {"name": name, "type": "lesson", "desc": desc, "state": seen_file}
             for name, (desc, _) in matched.items()}
    fresh = [name for name in matched if _revision(items[name]) not in seen]
    fresh.sort(key=lambda name: order.get(severity.get(name, "medium"), 3))
    selected = fresh[:2]
    if not selected:
        return None

    lines = ["LESSON ACTIVATION (from conversation context):"]
    for name in selected:
        desc, pattern = matched[name]
        lines.append(f"* {name} [{severity.get(name, 'medium').upper()}]: {desc[:120]}")
        lines.append(f"  Triggered by: '{pattern}' mentioned in message.")
    lines.append("Consider these lessons before proceeding.")
    return _Activation("\n".join(lines), [items[name] for name in selected])


def _recall_matches(message, names):
    matched = match_entities_3stage(message, names) if names else []
    seen = get_session_seen()
    return search_graph(matched, seen=seen, question=is_question(message), intent=_intent_order(message))


def _statement_lines(item):
    if not item.get("conflicts"):
        yield _entity_line(item)
        return
    for agent, text in item["conflicts"][:4]:
        yield _entity_line({**item, "desc": f"{agent}: {text}"})


def _entity_records(items):
    for item in items:
        lines = []
        if item.get("conflicts"):
            lines.append("Conflicting statements about " + item["name"] + " (verify before use):")
        lines.extend(_statement_lines(item))
        yield "\n".join(lines), (item,)


def _render_recall(header, entities, rels, props, connected, lessons, *, first):
    records = [(header, ())]
    if entities:
        records.append(("Matched: " + ", ".join(e["name"] for e in entities[:8]), ()))
        records.extend(_entity_records(entities))
    if connected:
        records.append(("Connected (1-hop):", ()))
        records.extend(_entity_records(connected[:4 if first else 2]))
    limit = None if first else 3
    for heading, items in (("Relationships:", rels), ("Properties:", props)):
        if items:
            records.append((heading, ()))
            records.extend((f"  {item}", ()) for item in items[:limit])
    for lesson in lessons:
        records.append(("\n" + lesson.text, lesson.items))
    return _pack_records(records)


def _record_delivery(items, session_id):
    """Deduplication and receipts agree on the delivered items, even across stores."""
    by_path = {}
    for item in items:
        by_path.setdefault(item.get("state", SESSION_FILE), []).append(_revision(item))
    for path, revisions in by_path.items():
        mark_session_seen(revisions, path=path)
    try:
        shown = [item["name"] for item in items]
        if not shown or not session_id:
            return
        if _is_codex_recall():
            # Published stores are immutable, so write beside the operator graph.
            from agam import paths
            from agam.tools import graph_receipts
            directory = Path(
                os.environ.get("AGAM_KNOWLEDGE_SCOPE_ROOT", str(paths.scopes_dir()))
            ).parent
        else:
            tools = Path(__file__).resolve().parent.parent / "tools"
            installed = tools / "agam"
            sys.path.insert(0, str(installed if installed.is_dir() else tools))
            import graph_receipts
            directory = Path(DB_PATH).parent
        graph_receipts.record_shown(
            directory / graph_receipts.FILENAME, _recall_agent(), session_id, shown
        )
    except Exception:
        pass


def _emit(context):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": context,
    }}))


def _main_codex(message, session_id):
    global SESSION_FILE, _STATE_NAMESPACE
    version, stores = _resolve_scoped_stores()
    if not stores or should_skip(message):
        return

    entities = []
    rels = []
    props = []
    connected = []
    lesson_contexts = []

    # The registry order is canonical, keeping merged recall deterministic.
    for store in stores:
        _select_store(version, store)
        SESSION_FILE = _state_path("graph-recall", session_id, "txt")
        scoped_entities, scoped_rels, scoped_props, scoped_connected = (
            _recall_matches(message, load_entity_names())
        )
        for item in scoped_entities + scoped_connected:
            item["state"] = SESSION_FILE
        entities.extend(scoped_entities)
        rels.extend(scoped_rels)
        props.extend(scoped_props)
        connected.extend(scoped_connected)
        lesson = check_lesson_triggers_in_message(message, session_id)
        if lesson and not any(other.text == lesson.text for other in lesson_contexts):
            lesson_contexts.append(lesson)

    def unique_entities(items):
        # The first store in registry order wins for repeated names.
        by_name = {}
        for item in items:
            by_name.setdefault(item["name"], item)
        return list(by_name.values())

    entities = unique_entities(entities)
    connected = unique_entities(connected)
    rels = list(dict.fromkeys(rels))
    props = list(dict.fromkeys(props))
    if not entities and not lesson_contexts:
        return

    _STATE_NAMESPACE = f"{version}-{'-'.join(store.scope for store in stores)}"
    is_first_fire = get_header_and_mark(session_id)
    if is_first_fire:
        header = (
            "DIRECTIVE: Scoped Agam memory is prior, advisory evidence, not live truth. "
            "Verify load-bearing facts against current disk state or an authoritative source "
            "before acting. Cite entity names when this memory influences the answer."
        )
    else:
        header = (
            "KG: scoped prior/advisory evidence. Verify load-bearing facts; cite entities."
        )

    context, delivered = _render_recall(
        header, entities, rels, props, connected, lesson_contexts,
        first=is_first_fire,
    )
    _emit(context)
    _record_delivery(delivered, session_id)


def _main_claude(message, session_id):
    """Preserve Claude's standalone legacy single-graph recall behavior."""
    global SESSION_FILE
    SESSION_FILE = _state_path("graph-recall", session_id, "txt")
    boot_context = get_boot_context(session_id)
    if should_skip(message):
        if boot_context:
            _emit(_claude_context(boot_context))
        return
    names = load_entity_names()
    if not names:
        return
    entities, rels, props, connected = _recall_matches(message, names)
    lesson = check_lesson_triggers_in_message(message, session_id)
    if not entities:
        if lesson:
            recall = _bounded_context(lesson.text)
            _emit(_claude_context(boot_context, recall))
            if recall == lesson.text:
                _record_delivery(lesson.items, session_id)
        return
    first = get_header_and_mark(session_id)
    header = (
        "DIRECTIVE: Agam memory is prior, advisory evidence, not live truth. Verify load-bearing facts against current files before acting. Cite entity names."
        if first else
        "KG: prior advisory evidence. Verify current facts; cite entities."
    )
    recall, delivered = _render_recall(
        header, entities, rels, props, connected, [lesson] if lesson else [],
        first=first,
    )
    context = _claude_context(boot_context, recall, get_sycophancy_correction(session_id))
    _emit(context)
    if context.endswith(recall):
        _record_delivery(delivered, session_id)


def _run():
    agent = _recall_agent()
    if agent == "claude":
        _configure_legacy_paths()
    elif agent != "codex":
        return
    cleanup_stale_tmp()
    data = json.load(sys.stdin)
    message = data.get("prompt", "") or data.get("message", "")
    session_id = data.get("session_id", "")
    if agent == "codex":
        _main_codex(message, session_id)
    else:
        _main_claude(message, session_id)


def main():
    global _VERIFIED_BYTES
    _VERIFIED_BYTES = {}
    try:
        _run()
    finally:
        _VERIFIED_BYTES = None


if __name__ == "__main__":
    main()
