"""Policy-bound conversation evidence and incremental authorized views."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


AGENTS = frozenset({"claude", "codex", "cursor"})
MAX_TEXT_BYTES = 1024 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_COLUMNS = "seq,event_id,message_key,source_id,source_agent,session_id,turn_id,role,text,recorded_at,supersedes"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 event_id TEXT NOT NULL UNIQUE,
 message_key TEXT NOT NULL,
 source_id TEXT NOT NULL,
 source_agent TEXT NOT NULL,
 session_id TEXT NOT NULL,
 turn_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('user','assistant')),
 text TEXT NOT NULL,
 recorded_at TEXT NOT NULL,
 supersedes TEXT
);
CREATE INDEX IF NOT EXISTS events_message ON events(message_key,seq DESC);
CREATE INDEX IF NOT EXISTS events_source ON events(source_id,seq DESC);
PRAGMA user_version=1;
"""

_SEARCH_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(text,content='events',content_rowid='seq');
CREATE TRIGGER IF NOT EXISTS events_fts_insert AFTER INSERT ON events BEGIN
 INSERT INTO events_fts(rowid,text) VALUES(new.seq,new.text);
END;
"""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _path(root, *parts, create=False):
    root = Path(os.path.abspath(root))
    target = root.joinpath(*parts)
    target.relative_to(root)
    for ancestor in reversed(target.parents):
        if ancestor.is_symlink():
            raise OSError("continuity_symlink")
    if create:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.is_symlink():
        raise OSError("continuity_symlink")
    if target.exists() and not target.is_file():
        raise OSError("continuity_not_regular")
    return target


def _read_json(path, limit=1024 * 1024):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit or before.st_mode & 0o022:
            raise ValueError("continuity_untrusted_file")
        raw = b""
        while len(raw) <= limit:
            chunk = os.read(descriptor, min(65536, limit + 1 - len(raw)))
            if not chunk:
                break
            raw += chunk
        after = os.fstat(descriptor)
        if len(raw) > limit or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("continuity_changed_file")
        return json.loads(raw)
    finally:
        os.close(descriptor)


def load_policy(root):
    try:
        policy = _read_json(_path(root, "config.json"))
        if not isinstance(policy, dict) or set(policy) != {"version", "sources", "profiles", "agents"}:
            return None
        if type(policy["version"]) is not int or policy["version"] != 1:
            return None
        sources, profiles, agents = (policy[key] for key in ("sources", "profiles", "agents"))
        if not all(isinstance(value, dict) for value in (sources, profiles, agents)):
            return None
        for name, source in sources.items():
            if not _NAME.fullmatch(name) or not isinstance(source, dict) or set(source) != {"root", "writers"}:
                return None
            if not isinstance(source["root"], str) or not os.path.isabs(source["root"]) or os.path.normpath(source["root"]) != source["root"]:
                return None
            if not isinstance(source["writers"], list) or not all(isinstance(agent, str) and agent in AGENTS for agent in source["writers"]):
                return None
        for name, profile in profiles.items():
            if not _NAME.fullmatch(name) or not isinstance(profile, dict) or set(profile) != {"sources", "readers"}:
                return None
            if not isinstance(profile["sources"], list) or not all(isinstance(source, str) and source in sources for source in profile["sources"]):
                return None
            if not isinstance(profile["readers"], list) or not all(isinstance(agent, str) and agent in AGENTS for agent in profile["readers"]):
                return None
        for name, agent in agents.items():
            if name not in AGENTS or not isinstance(agent, dict) or set(agent) != {"capture", "recall", "profile"}:
                return None
            if type(agent["capture"]) is not bool or type(agent["recall"]) is not bool or not isinstance(agent["profile"], str) or agent["profile"] not in profiles:
                return None
        return policy
    except (OSError, ValueError, TypeError, UnicodeError):
        return None


def _source(policy, agent, cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    cwd = os.path.normpath(cwd)
    matches = [(len(source["root"]), name) for name, source in policy["sources"].items()
               if agent in source["writers"] and (cwd == source["root"] or cwd.startswith(source["root"].rstrip(os.sep) + os.sep))]
    if not matches:
        return None
    matches.sort(reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None
    return matches[0][1]


_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_USER_END = re.compile(r"[\s/:@?#]")
_USERINFO_END = re.compile(r"[\s?]")
# Rule: a value is secret when the name before ':' or '=' ends in a secret keyword
# (DB_PASSWORD, GITHUB_TOKEN, PGPASSWORD, AWS_SECRET_ACCESS_KEY; not token_count, secretary
# or a whole-word max_/min_ limit), or, with only a space between, when that name is a
# compound name or flag (client_secret, --password) that is not itself another name's value.
_KEYWORD = r"(?<!(?<![^\W_])max[_-])(?<!(?<![^\W_])min[_-])(?:password|passwd|token|secret(?:[_-]access)?(?:[_-]key)?|api[_-]?key)(?![\w-])"
_VALUE = r"(?!\[REDACTED\])(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
_CREDENTIAL = re.compile(r"(?i)(" + _KEYWORD + r"[\"']?\s*[:=]\s*)" + _VALUE)
_SPACED_CREDENTIAL = re.compile(r"(?i)(?<![\w-])(?<![:=])(?<![:=] )([\w-]*[_-]" + _KEYWORD + r"[ \t]+)(?![:=])" + _VALUE)


def _private_keys(text):
    # Leftmost BEGIN to its nearest END; a BEGIN without an END ends the scan (linear time).
    parts, position = [], 0
    while True:
        begin = _KEY_BEGIN.search(text, position)
        end = _KEY_END.search(text, begin.end()) if begin else None
        if not end:
            break
        parts += [text[position:begin.start()], "[REDACTED PRIVATE KEY]"]
        position = end.end()
    return "".join(parts) + text[position:]


def _url_passwords(text):
    # scheme://[user]:password@host: the password runs to the last @ before ? or whitespace.
    parts, position, start = [], 0, text.find("://")
    while start != -1:
        stop = _USER_END.search(text, start + 3)
        if not stop or text[stop.start()] != ":":
            start = text.find("://", start + 3)
            continue
        colon = stop.start()
        limit = _USERINFO_END.search(text, colon + 1)
        limit = limit.start() if limit else len(text)
        at = text.rfind("@", colon + 1, limit)
        if at == -1:
            start = text.find("://", limit)
            continue
        parts += [text[position:colon + 1], "[REDACTED]"]
        position = at
        start = text.find("://", at)
    return "".join(parts) + text[position:]


def redact(text):
    text = _private_keys(text)
    text = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[A-Z0-9]{16})\b", "[REDACTED]", text)
    text = re.sub(r"(?i)\b(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)(?!\[REDACTED\])[^\s,;\"']+", r"\1[REDACTED]", text)
    text = _url_passwords(text)
    text = _CREDENTIAL.sub(r"\1[REDACTED]", text)
    return _SPACED_CREDENTIAL.sub(r"\1[REDACTED]", text)


def _connect(path, *, write=False, indexed=False):
    if write:
        connection = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        if connection.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            connection.close()
            raise ValueError('continuity_schema')
        os.chmod(path, 0o600)
        connection.executescript(_SCHEMA)
        if indexed:
            connection.executescript(_SEARCH_SCHEMA)
    else:
        connection = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=ro", uri=True, timeout=1, isolation_level=None)
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
            connection.close()
            raise ValueError("continuity_schema")
    connection.row_factory = sqlite3.Row
    return connection


def _meta(connection, key, default="0"):
    row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _set_meta(connection, key, value):
    connection.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _record(connection, *, source, agent, session_id, turn_id, role, text):
    values = (session_id, turn_id, text)
    if role not in ("user", "assistant") or any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in values):
        raise ValueError("continuity_invalid_event")
    if len(session_id) > 512 or len(turn_id) > 512 or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError("continuity_event_too_large")
    text = redact(text)
    message_key = _digest([source, agent, session_id, turn_id, role])
    event_id = _digest([message_key, text])
    existing = connection.execute("SELECT seq FROM events WHERE event_id=?", (event_id,)).fetchone()
    if existing:
        return existing[0], event_id
    previous = connection.execute("SELECT event_id FROM events WHERE message_key=? ORDER BY seq DESC LIMIT 1", (message_key,)).fetchone()
    cursor = connection.execute(
        "INSERT INTO events(event_id,message_key,source_id,source_agent,session_id,turn_id,role,text,recorded_at,supersedes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (event_id, message_key, source, agent, session_id, turn_id, role, text, datetime.now(timezone.utc).isoformat(), previous[0] if previous else None),
    )
    return cursor.lastrowid, event_id


def capture(root, *, agent, session_id, turn_id, role, text, cwd):
    policy = load_policy(root)
    if not isinstance(agent, str) or agent not in AGENTS or policy is None or policy["agents"].get(agent, {}).get("capture") is not True:
        return {"status": "disabled"}
    values = (session_id, turn_id, text)
    if role not in ("user", "assistant") or any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in values):
        return {"status": "invalid"}
    if len(session_id) > 512 or len(turn_id) > 512 or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        return {"status": "invalid", "reason": "event_too_large"}
    source = _source(policy, agent, cwd)
    if source is None:
        return {"status": "denied", "reason": "source_not_authorized"}
    connection = _connect(_path(root, "private", "evidence.sqlite", create=True), write=True)
    try:
        connection.execute("BEGIN IMMEDIATE")
        captured, event_id = _record(connection, source=source, agent=agent, session_id=session_id,
                                     turn_id=turn_id, role=role, text=text)
        if load_policy(root) != policy:
            raise ValueError("continuity_policy_changed")
        connection.commit()
    finally:
        connection.close()
    # Publication/queue/model failures cannot roll back captured evidence.
    result = {"status": "captured", "event_id": event_id, "captured_through": captured}
    try:
        progress = publish_pending(root)
        profile = policy["agents"][agent]["profile"]
        if source in policy["profiles"][profile]["sources"] and progress.get(profile, 0) >= captured:
            result.update(status="ready", published_through=progress[profile])
    except (OSError, ValueError, sqlite3.Error):
        result["reason"] = "publication_pending"
    return result


def publish_pending(root):
    policy = load_policy(root)
    if policy is None:
        return {}
    private_path = _path(root, "private", "evidence.sqlite")
    if not private_path.exists():
        return {}
    evidence = _connect(private_path)
    progress = {}
    digest = _digest(policy)
    try:
        through = evidence.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        for name, profile in policy["profiles"].items():
            destination = _connect(_path(root, "authorized", name, "history.sqlite", create=True), write=True, indexed=True)
            try:
                destination.execute("BEGIN IMMEDIATE")
                previous_digest = _meta(destination, "policy", "")
                if previous_digest and previous_digest != digest:
                    raise ValueError("continuity_policy_changed")
                cursor = int(_meta(destination, "published_through"))
                rows = evidence.execute(f"SELECT {_COLUMNS} FROM events WHERE seq>? AND seq<=? ORDER BY seq", (cursor, through))
                for row in rows:
                    if row["source_id"] in profile["sources"]:
                        destination.execute(f"INSERT OR IGNORE INTO events({_COLUMNS}) VALUES({','.join('?' for _ in range(11))})", tuple(row))
                if _digest(load_policy(root)) != digest:
                    raise ValueError("continuity_policy_changed")
                _set_meta(destination, "policy", digest)
                _set_meta(destination, "profile", name)
                _set_meta(destination, "published_through", through)
                destination.commit()
                progress[name] = through
            finally:
                destination.close()
    finally:
        evidence.close()
    return progress


def search(root, *, agent, query="", limit=12, project="", exclude_session="", event_id=""):
    policy = load_policy(root)
    if not isinstance(agent, str) or agent not in AGENTS or policy is None or policy["agents"].get(agent, {}).get("recall") is not True:
        return []
    name = policy["agents"][agent]["profile"]
    if agent not in policy["profiles"][name]["readers"]:
        return []
    sources = policy['profiles'][name]['sources']
    if not sources:
        return []
    try:
        path = _path(root, "authorized", name, "history.sqlite")
        if not path.exists():
            return []
        connection = _connect(path)
        try:
            if _meta(connection, "policy", "") != _digest(policy) or _meta(connection, "profile", "") != name:
                return []
            limit = max(1, min(int(limit), 50))
            where = "NOT EXISTS(SELECT 1 FROM events newer WHERE newer.message_key=e.message_key AND newer.seq>e.seq)" + " AND e.source_id IN (" + ",".join("?" for _ in sources) + ")"
            parameters = list(sources)
            if project:
                where += " AND e.source_id=?"
                parameters.append(project)
            if event_id:
                where += " AND e.event_id=?"
                parameters.append(event_id)
            if exclude_session:
                where += " AND NOT(e.source_agent=? AND e.session_id=?)"
                parameters.extend((agent, exclude_session))
            tokens = [] if event_id else re.findall(r"\w+", str(query), flags=re.UNICODE)[:16]
            if tokens:
                match = " OR ".join('"' + token + '"' for token in tokens)
                sql = "SELECT e.* FROM events_fts JOIN events e ON e.seq=events_fts.rowid WHERE events_fts MATCH ? AND " + where + " ORDER BY bm25(events_fts),e.seq DESC LIMIT ?"
                parameters = [match, *parameters, limit]
            else:
                sql = "SELECT e.* FROM events e WHERE " + where + " ORDER BY e.seq DESC LIMIT ?"
                parameters.append(limit)
            records = [dict(row) for row in connection.execute(sql, parameters)]
            return records if _digest(load_policy(root)) == _digest(policy) else []
        finally:
            connection.close()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []
