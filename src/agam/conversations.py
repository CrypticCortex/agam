"""Policy-bound conversation evidence and incremental authorized views."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


if __package__:
    from . import work_memory
else:
    import work_memory

WITHDRAWN = work_memory.WITHDRAWN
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

_SEARCH_SCHEMA = work_memory.SCHEMA + """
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


def _read_json(path, limit=1024 * 1024, *, private=False):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        before = os.fstat(descriptor)
        if private and (stat.S_IMODE(before.st_mode) != 0o600 or before.st_uid != os.getuid()):
            raise ValueError("continuity_untrusted_file")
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
            # normpath keeps a leading "//", which would prefix-match every path and outrank a "/" root.
            if source["root"].startswith("//"):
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


def canonical_cwd(root, policy, cwd):
    """A linked checkout's path under its source root, when the identity module is installed."""
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return cwd
    try:
        if __package__:
            from . import repo_identity
        else:
            import repo_identity
        resolve = repo_identity.canonical_cwd
    except (ImportError, AttributeError):
        return cwd
    return resolve(root, policy, cwd)


def _source(policy, agent, cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    cwd = os.path.normpath(cwd)
    # The most specific source owns the directory; a broader source never stands in for one the agent may not write.
    matches = [(len(source["root"]), name) for name, source in policy["sources"].items()
               if cwd == source["root"] or cwd.startswith(source["root"].rstrip(os.sep) + os.sep)]
    if not matches:
        return None
    matches.sort(reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None
    return matches[0][1] if agent in policy["sources"][matches[0][1]]["writers"] else None


# Rule 5: a BEGIN ... PRIVATE KEY... line opens a key block (RSA, EC, OPENSSH, ENCRYPTED, PGP ... BLOCK).
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY[A-Z0-9 ]*-----")
# Rule 7: known-prefix tokens (sk-, ghp_, github_pat_, xox?-, AKIA) are redacted wherever they appear.
_KNOWN_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[A-Z0-9]{16})\b")
# Rule 1: <name><optional quote><optional spaces>[:=]<optional spaces>, then the value (decided in _named_values).
_NAMED = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+)[\"']?\s*[:=]\s*")
# Rule 1: the secret keywords; a keyword followed by more letters is part of an ordinary word (tokens, secretary).
_KEYWORD = re.compile(r"(?i)password|passwd|pwd|token|secret|api[_-]?key|private[_-]?key|access[_-]?key")
# Rule 1a: a name whose last word part is one of these describes a setting, not a secret.
_EXEMPT_LAST_PART = frozenset("count counts length len limit size budget usage type name env header id".split())
_NAME_PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
# Rule 1: a quoted value runs to its closing quote; a backslash-escaped quote does not close it.
_CLOSED = {'"': re.compile(r'"(?:[^"\\]|\\[\s\S])*"'), "'": re.compile(r"'(?:[^'\\]|\\[\s\S])*'")}
# Rule 1: a quoted value with no closing quote runs to the end of the line.
_UNCLOSED = {'"': re.compile(r'"(?:[^"\\\n]|\\[^\n])*\\?'), "'": re.compile(r"'(?:[^'\\\n]|\\[^\n])*\\?")}
# Rule 1: an unquoted value runs to whitespace , or ; and keeps closing ) ] } only at its end.
_BARE = re.compile(r"[^\s,;]+")
# Rule 1c: a bare integer of at most six digits is a number, not a secret.
_SMALL_INTEGER = re.compile(r"[0-9]{1,6}\Z")
# Rule 1: a scheme word as the value (x-auth-token: Bearer abc) is followed by the secret itself.
_VALUE_SCHEME = re.compile(r"(?i)(?:bearer|basic|token|digest)\Z")
_GAP = re.compile(r"[ \t]+")
# Rule 3: --<name containing a secret keyword> followed by a space or '=' and a value.
_FLAG = re.compile(r"(?<![A-Za-z0-9_-])--([A-Za-z0-9_.-]+)(?:[ \t]+|=)")
# Rule 2: authorization, optional quote, ':' or '='; then optional quote, optional scheme word, value (see _authorization).
_AUTHORIZATION = re.compile(r"(?i)\bauthorization[\"']?\s*[:=]\s*")
_SCHEME_WORD = re.compile(r"([A-Za-z][A-Za-z0-9_.-]*)[ \t]+(?=[^\s,;])")
_AUTH_SCHEMES = frozenset(("bearer", "basic", "token", "digest"))
# Rule 2: a bare Bearer followed by a value of at least 16 non-space characters.
_BEARER = re.compile(r"(?i)\bbearer[ \t]+")
# Rule 4: the userinfo user part ends at the first of these; a ':' there starts a password.
_USER_END = re.compile(r"[\s/:@?#]")
_PORT_END = re.compile(r"[\s/?#]")
_WHITESPACE = re.compile(r"\s")


def _private_keys(text):
    # Rule 5: each BEGIN through its nearest END; a BEGIN with no END is redacted to the end (linear time).
    parts, position = [], 0
    while True:
        begin = _KEY_BEGIN.search(text, position)
        if not begin:
            break
        end = _KEY_END.search(text, begin.end())
        parts += [text[position:begin.start()], "[REDACTED PRIVATE KEY]"]
        if not end:
            return "".join(parts)
        position = end.end()
    return "".join(parts) + text[position:]


def _secret_name(name):
    # Rule 1b: a keyword counts only when not followed by a letter, or at a camelCase boundary (accessToken).
    for found in _KEYWORD.finditer(name):
        after = name[found.end():found.end() + 1]
        if not after.isalpha() or (after.isupper() and name[found.end() - 1].islower()):
            return True
    return False


def _quoted_end(text, start, unclosed):
    # Rules 1-3: (end, closed) of the quoted string at start; an escaped quote does not close it.
    quote = text[start]
    # A failed closed scan from an earlier quote proves none closes later (linear time).
    if unclosed.get(quote, len(text) + 1) > start:
        closed = _CLOSED[quote].match(text, start)
        if closed:
            return closed.end(), True
        unclosed[quote] = start
    return _UNCLOSED[quote].match(text, start).end(), False


def _value_end(text, start, unclosed):
    # Rules 1-3: where the value starting at start ends, or None when there is no value.
    if text[start:start + 1] in _CLOSED:
        return _quoted_end(text, start, unclosed)[0]
    bare = _BARE.match(text, start)
    if not bare:
        return None
    end = start + len(bare.group().rstrip(")]}"))
    return end if end > start else None


def _value_span(text, start, unclosed, outer=None):
    # Rule 2: (begin, end) of a value; a quoted value keeps its quotes, and a value inside an
    # outer quote ("Bearer x") ends at that quote's closing quote.
    if text[start:start + 1] in _CLOSED:
        end, closed = _quoted_end(text, start, unclosed)
        return start + 1, end - 1 if closed else end
    if outer is not None:
        end, closed = _quoted_end(text, outer, unclosed)
        if closed and end - 1 > start:
            return start, end - 1
    return start, _value_end(text, start, unclosed)


def _named_values(text):
    # Rule 1: redact the value after a secret name; an exempt name's value is scanned again for inner pairs.
    parts, position, start, unclosed = [], 0, 0, {}
    while True:
        match = _NAMED.search(text, start)
        if not match:
            break
        start = match.end()
        name = match.group(1)
        if not _secret_name(name):
            continue
        words = _NAME_PART.findall(name)
        if words and words[-1].lower() in _EXEMPT_LAST_PART:
            continue  # Rule 1a.
        if text.startswith(("{", "["), start):
            continue  # Rule 1d.
        # Only a secret name's value is measured; a long one is consumed, so the scan stays linear.
        end = _value_end(text, start, unclosed)
        if end is None or _SMALL_INTEGER.match(text[start:end]):
            continue  # Rule 1c.
        gap = _GAP.match(text, end)
        if _VALUE_SCHEME.match(text[start:end]) and gap and gap.end() < len(text) and not text[gap.end()].isspace():
            if text.startswith("[REDACTED]", gap.end()):
                continue
            token_end = _value_end(text, gap.end(), unclosed)
            if token_end is not None:
                parts += [text[position:gap.end()], "[REDACTED]"]
                position = start = token_end
                continue
        parts += [text[position:match.end()], "[REDACTED]"]
        position = start = end
    return "".join(parts) + text[position:]


def _flags(text):
    # Rule 3: redact the value of a --flag whose name contains a secret keyword.
    parts, position, start, unclosed = [], 0, 0, {}
    while True:
        match = _FLAG.search(text, start)
        if not match:
            break
        start = match.end()
        if not _secret_name(match.group(1)) or text.startswith("[REDACTED]", start):
            continue
        end = _value_end(text, start, unclosed)
        if end is None:
            continue
        parts += [text[position:match.end()], "[REDACTED]"]
        position = start = end
    return "".join(parts) + text[position:]


def _authorization(text):
    # Rule 2: keep a known scheme word; an unknown word may be the secret itself, so it is redacted too.
    parts, position, start, unclosed = [], 0, 0, {}
    while True:
        match = _AUTHORIZATION.search(text, start)
        if not match:
            break
        start = cursor = match.end()
        outer = cursor if text[cursor:cursor + 1] in _CLOSED else None
        cursor += outer is not None
        scheme = _SCHEME_WORD.match(text, cursor)
        begin, end = _value_span(text, scheme.end() if scheme else cursor, unclosed, outer)
        if end is None or end <= begin or text.startswith("[REDACTED]", begin):
            continue
        if scheme and scheme.group(1).lower() not in _AUTH_SCHEMES:
            parts += [text[position:cursor], "[REDACTED]", text[scheme.end(1):begin], "[REDACTED]"]
        else:
            parts += [text[position:begin], "[REDACTED]"]
        position = start = end
    return "".join(parts) + text[position:]


_MARKER_TEXT = re.compile(r"\[REDACTED(?: PRIVATE KEY)?\]?|PRIVATE KEY\]|\s")


def _token_length(value):
    # Rule 2: non-space characters, not counting redaction markers or pieces of them.
    return len(_MARKER_TEXT.sub("", value))


def _bearers(text):
    # Rule 2: a bare Bearer value of at least 16 non-space characters, ending like a named value.
    parts, position, start, unclosed = [], 0, 0, {}
    while True:
        match = _BEARER.search(text, start)
        if not match:
            break
        start = match.end()
        begin, end = _value_span(text, start, unclosed)
        if end is None or text.startswith("[REDACTED]", begin) or _token_length(text[begin:end]) < 16:
            continue
        parts += [text[position:begin], "[REDACTED]"]
        position = start = end
    return "".join(parts) + text[position:]


def _url_passwords(text):
    # Rule 4: scheme://[user]:password@host, redacted to the last @ before whitespace, unless all digits up to / ? # (a port).
    parts, position, start = [], 0, text.find("://")
    while start != -1:
        stop = _USER_END.search(text, start + 3)
        if not stop or text[stop.start()] != ":":
            start = text.find("://", start + 3)
            continue
        colon = stop.start()
        port_end = _PORT_END.search(text, colon + 1)
        port = text[colon + 1:port_end.start() if port_end else len(text)]
        if port.isdigit() and port.isascii():
            start = text.find("://", colon + 1)
            continue
        limit = _WHITESPACE.search(text, colon + 1)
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
    # Fail closed: when a rule must choose between leaking a possible secret and damaging text, it redacts.
    text = _private_keys(text)
    text = _KNOWN_TOKEN.sub("[REDACTED]", text)
    text = _flags(text)
    text = _named_values(text)
    text = _authorization(text)
    # URL and bare Bearer run last: earlier rules shorten quoted values, which would change what they see.
    text = _url_passwords(text)
    return _bearers(text)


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


def _sync_notes(db, source):
    """Catch up this source's private index under BEGIN IMMEDIATE, only for conditional writes.

    A published view can lag or be unavailable after a policy change. Replay the same
    slot, revision, withdrawal and fork logic here without a second copy of the text.
    """
    key = "note_index_v3:" + source
    seq = int(_meta(db, key))
    rows = db.execute("SELECT * FROM events WHERE source_id=? AND seq>? ORDER BY seq", (source, seq))
    for row in rows:
        work_memory.index_event(db, row)
        seq = row["seq"]
    _set_meta(db, key, seq)


def _record(connection, *, source, agent, session_id, turn_id, role, text, withdraw=False, before_import=None):
    values = (session_id, turn_id, text)
    if role not in ("user", "assistant") or any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in values):
        raise ValueError("continuity_invalid_event")
    if len(session_id) > 512 or len(turn_id) > 512 or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError("continuity_event_too_large")
    if not withdraw and _meta(connection, _withdrawal_key(source, agent, session_id), ""):
        raise ValueError("session_withdrawn")
    text = redact(text)
    message_key = _digest([source, agent, session_id, turn_id, role])
    event_id = _digest([message_key, text, "withdraw"]) if withdraw else _digest([message_key, text])
    existing = connection.execute("SELECT seq FROM events WHERE event_id=?", (event_id,)).fetchone()
    if existing:
        return existing[0], event_id
    previous = connection.execute(
        "SELECT event_id,text,seq FROM events WHERE message_key=? ORDER BY seq DESC LIMIT 1", (message_key,),
    ).fetchone()
    if before_import is not None and role == "assistant":
        # A transcript orders its own revisions. Only records already present
        # before this batch can conflict with a newly imported note.
        reused = previous and previous["seq"] <= before_import
        parsed = work_memory.parse(text)
        if parsed:
            _sync_notes(connection, source)
            if reused or connection.execute(
                "SELECT 1 FROM work_notes WHERE source_id=? AND slot=? AND seq<=? LIMIT 1",
                (source, work_memory.slot(*parsed), before_import),
            ).fetchone():
                return _record(connection, source=source, agent=agent, session_id=session_id,
                               turn_id=work_memory.IMPORT_REVIEW + event_id, role=role, text=text)
        elif reused and work_memory.parse(previous["text"]):
            raise ValueError("reconciliation_required")
    cursor = connection.execute(
        "INSERT INTO events(event_id,message_key,source_id,source_agent,session_id,turn_id,role,text,recorded_at,supersedes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (event_id, message_key, source, agent, session_id, turn_id, role, text, datetime.now(timezone.utc).isoformat(), previous[0] if previous else None),
    )
    return cursor.lastrowid, event_id


def resolve(root, *, agent, session_id, cwd, event_id, reason):
    """Only the explicit CLI action can resolve an active warning by exact ID."""
    if not isinstance(event_id, str) or not work_memory.EVENT_ID.fullmatch(event_id):
        return {"status": "invalid"}
    return capture(root, agent=agent, session_id=session_id, cwd=cwd, turn_id="note",
                   role="assistant", text=reason, note=True, _resolves=event_id)


def _authorized_anchor(policy, source, agent, raw, kind):
    """Recheck each recorded file's owner without opening paths from memory."""
    def allowed(file):
        for name in ("source_path", "path"):
            path = file[name]
            if (not isinstance(path, str) or len(os.fsencode(path)) > 400 or redact(path) != path
                    or any(p in {"", ".", "..", ".git"} for p in path.split("/"))
                    or any(ord(c) < 32 for c in path)):
                return False
        absolute = os.path.join(policy["sources"][source]["root"], file["source_path"])
        path = "/" + file["path"]
        return (absolute.endswith(path) and ref["repo"] == _digest(absolute[:-len(path)] or "/")
                and bool(work_memory.EVENT_ID.fullmatch(file["sha256"]))
                and _source(policy, agent, absolute) == source)

    try:
        ref = json.loads(raw)
        fields = {"path", "source_path", "sha256"}
        if (not isinstance(ref, dict) or len(raw.encode()) > 4096
                or set(ref) - {"files", "test_result", "claim"} != fields | {"repo", "commit"}
                or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", ref["commit"])):
            return False
        if "test_result" in ref and ref["test_result"] not in ("passed", "failed"):
            return False
        if "claim" in ref:
            claim = ref["claim"]
            if (not isinstance(claim, dict) or set(claim) != {"selector", "textual", "expected_sha256"}
                    or not isinstance(claim["textual"], bool)
                    or not work_memory.EVENT_ID.fullmatch(claim["expected_sha256"])
                    or not isinstance(claim["selector"], str) or not 1 <= len(claim["selector"].encode()) <= 256
                    or redact(claim["selector"]) != claim["selector"]):
                return False
        extra = ref.get("files", [])
        return (isinstance(extra, list) and len(extra) <= 3 and (not extra or kind == "handoff")
                and allowed(ref) and all(isinstance(f, dict) and set(f) == fields and allowed(f) for f in extra))
    except (TypeError, ValueError, RecursionError):
        return False


def _visible_note(policy, row, db, *, private=False):
    """During publication a parent's projection is definitive. Writers must check its lineage."""
    while work_memory.explicit_note(row):
        note = work_memory.parse(row["text"], explicit=True)
        if not note:
            return "\nEvidence: " not in row["text"]
        values = note[2]
        if "Evidence" in values and not _authorized_anchor(policy, row["source_id"], row["source_agent"], values["Evidence"], note[1]):
            return False
        for origin in work_memory.review_sources(values):
            if not db.execute("SELECT 1 FROM events WHERE event_id=? AND source_id=? AND seq<? AND text<>?",
                              (origin, row["source_id"], row["seq"], WITHDRAWN)).fetchone():
                return False
        parent = values.get("Based on") or values.get("Resolves")
        if not parent:
            return True
        row = db.execute(
            "SELECT * FROM events WHERE event_id=? AND source_id=? AND seq<? AND text<>?",
            (parent, row["source_id"], row["seq"], WITHDRAWN),
        ).fetchone()
        if not row or not private:
            return bool(row)
    return True


def _check_revision(db, policy, source, agent, session_id, text, based_on, resolves):
    """Validate the requested parent without disclosing the current event ID."""
    _sync_notes(db, source)
    parent = db.execute(
        """SELECT n.work,n.slot,n.kind,n.current,e.seq,e.turn_id,e.text,e.source_id,e.source_agent
           FROM work_notes n JOIN events e USING(seq)
           WHERE n.source_id=? AND e.event_id=?""", (source, based_on or resolves),
    ).fetchone()
    if not parent or not _visible_note(policy, parent, db, private=True):
        return None
    if resolves:
        if parent["kind"] != "failure":
            return None
        text = work_memory.format_note("resolution", parent["work"], {"Resolves": resolves, "Reason": text})
    else:
        text += "\nBased on: " + based_on
        parsed = work_memory.parse(redact(text), explicit=True)
        if not parsed or parsed[2].get("Based on") != based_on:
            raise ValueError("invalid_guard")
        if parsed[1] != parent["kind"] or work_memory.slot(*parsed) != parent["slot"]:
            return None
    if not parent["current"]:
        # Identical retries remain idempotent across intervening, unrelated activity.
        retry = db.execute(
            """SELECT e.turn_id FROM work_notes n JOIN events e USING(seq)
               WHERE n.source_id=? AND n.previous=? AND (n.current=1 OR n.kind='conflict')
               AND e.source_agent=? AND e.session_id=? AND e.text=?""",
            (source, based_on or resolves, agent, session_id, redact(text)),
        ).fetchone()
        if retry:
            return text, retry[0]
        if resolves:
            return None
    return text, work_memory.next_turn(db, source, agent, session_id, redact(text))


def capture(root, *, agent, session_id, turn_id, role, text, cwd, note=False, observed=False,
            based_on="", _resolves="", _expected_snapshot=None):
    policy = load_policy(root)
    if not isinstance(agent, str) or agent not in AGENTS or policy is None or policy["agents"].get(agent, {}).get("capture") is not True:
        return {"status": "disabled"}
    values = (session_id, turn_id, text)
    if role not in ("user", "assistant") or any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in values):
        return {"status": "invalid"}
    if len(session_id) > 512 or len(turn_id) > 512 or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        return {"status": "invalid", "reason": "event_too_large"}
    if work_memory.reserved_turn(turn_id) and not (observed and turn_id.startswith(work_memory.OBSERVED)):
        return {"status": "invalid", "reason": "reserved_turn_id"}
    source = _source(policy, agent, canonical_cwd(root, policy, cwd))
    if source is None:
        return {"status": "denied", "reason": "source_not_authorized"}
    if note and (parsed := work_memory.parse(text, explicit=True)) and not _resolves:
        clean = work_memory.parse(redact(text), explicit=True)
        if not clean or clean[2].keys() != parsed[2].keys():
            return {"status": "invalid"}
        if "Evidence" in clean[2] and not _authorized_anchor(policy, source, agent, clean[2]["Evidence"], parsed[1]):
            return {"status": "denied"}
        if work_memory.review_sources(parsed[2]) and _expected_snapshot is None:
            return {"status": "invalid"}
        if parsed[1] == "resolution" or "Based on" in parsed[2]:
            return {"status": "invalid"}
    guarded = based_on or _resolves
    if guarded:
        if not note or role != "assistant" or not isinstance(guarded, str) or not work_memory.EVENT_ID.fullmatch(guarded):
            return {"status": "invalid"}
        config = policy["agents"][agent]
        profile = policy["profiles"][config["profile"]]
        if not config["recall"] or agent not in profile["readers"] or source not in profile["sources"]:
            return {"status": "denied"}
    connection = _connect(_path(root, "private", "evidence.sqlite", create=True), write=True)
    conflict = False
    try:
        if guarded:
            connection.executescript(work_memory.SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        if _meta(connection, _withdrawal_key(source, agent, session_id), ""):
            return {"status": "withdrawn"}
        if _expected_snapshot is not None:
            # A suggestion must still describe this source when its writer gets the lock.
            digest, project, through = _expected_snapshot
            if digest != _digest(policy) or project != source or connection.execute(
                    "SELECT 1 FROM events WHERE source_id=? AND seq>? LIMIT 1", (source, through)).fetchone():
                return {"status": "unavailable"}
        if guarded:
            try:
                revision = _check_revision(connection, policy, source, agent, session_id, text, based_on, _resolves)
            except ValueError:
                return {"status": "invalid"}
            if not revision:
                return {"status": "denied"}
            text, turn_id = revision
        elif note:
            turn_id = work_memory.next_turn(connection, source, agent, session_id, redact(text))
        captured, event_id = _record(connection, source=source, agent=agent, session_id=session_id,
                                     turn_id=turn_id, role=role, text=text)
        if guarded:
            _sync_notes(connection, source)
            record = connection.execute("SELECT kind FROM work_notes WHERE seq=?", (captured,)).fetchone()
            if not record:
                return {"status": "invalid"}
            conflict = record["kind"] == "conflict"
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
    if conflict:
        result["status"] = "conflict"
    return result


def _identity(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except FileNotFoundError:
        return None


def _locked_view(root, name):
    """Open an authorized view with its write lock held; a rebuild may replace the file while this waits."""
    path = _path(root, "authorized", name, "history.sqlite", create=True)
    while True:
        before, view = _identity(path), None
        try:
            view = _connect(path, write=True, indexed=True)
            view.execute("BEGIN IMMEDIATE")
            if before and _identity(path) == before:
                return view
        except sqlite3.Error:
            # SQLite refuses to write a file that was replaced; any other fault is real.
            if before is None or _identity(path) == before:
                if view:
                    view.close()
                raise
        if view:
            view.close()


def _publish(root, evidence, view, policy, name):
    """Copy new authorized events into a view inside its open transaction, and commit."""
    digest = _digest(policy)
    previous_digest = _meta(view, "policy", "")
    if previous_digest and previous_digest != digest:
        raise ValueError("continuity_policy_changed")
    if not previous_digest:
        _set_meta(view, "index_version", work_memory.INDEX_VERSION)
    complete = int(_meta(view, "index_version")) >= work_memory.RUN_INDEX_VERSION
    cursor = int(_meta(view, "published_through"))
    through = evidence.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    rows = evidence.execute(f"SELECT {_COLUMNS} FROM events WHERE seq>? AND seq<=? ORDER BY seq", (cursor, through))
    for row in rows:
        if row["source_id"] in policy["profiles"][name]["sources"]:
            visible = _visible_note(policy, row, view)
            # Never put restricted text into the view or its FTS index, even transiently.
            # Replay its slot change so an older decision does not become current again.
            values = tuple(row) if visible else tuple(dict(row, text=WITHDRAWN).values())
            inserted = view.execute(
                f"INSERT OR IGNORE INTO events({_COLUMNS}) VALUES({','.join('?' for _ in range(11))})",
                values,
            )
            if inserted.rowcount:
                work_memory.index_event(view, row, complete=complete, visible=visible)
    if load_policy(root) != policy:
        raise ValueError("continuity_policy_changed")
    _set_meta(view, "policy", digest)
    _set_meta(view, "profile", name)
    _set_meta(view, "published_through", through)
    view.commit()
    return through


def publish_pending(root):
    policy = load_policy(root)
    if policy is None:
        return {}
    private_path = _path(root, "private", "evidence.sqlite")
    if not private_path.exists():
        return {}
    evidence = _connect(private_path)
    progress = {}
    try:
        for name in policy["profiles"]:
            view = _locked_view(root, name)
            try:
                progress[name] = _publish(root, evidence, view, policy, name)
            finally:
                view.close()
    finally:
        evidence.close()
    return progress


def _discard(path):
    for name in (path, path.with_name(path.name + "-journal")):
        name.unlink(missing_ok=True)


def rebuild_views(root):
    """Recreate every authorized view from private evidence; each old view stays until its replacement is complete."""
    policy = load_policy(root)
    if policy is None:
        return {}
    private_path = _path(root, "private", "evidence.sqlite")
    if not private_path.exists():
        return {}
    evidence = _connect(private_path)
    progress = {}
    try:
        with open(_path(root, "authorized", "rebuild.lock", create=True), "w") as lock:
            # One rebuild at a time, so a leftover temporary file always belongs to a dead one.
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in policy["profiles"]:
                target = _path(root, "authorized", name, "history.sqlite", create=True)
                temporary = _path(root, "authorized", name, "history.sqlite.rebuild")
                _discard(temporary)
                try:
                    fresh = _connect(temporary, write=True, indexed=True)
                    try:
                        fresh.execute("BEGIN IMMEDIATE")
                        _publish(root, evidence, fresh, policy, name)
                        # Hold the old view's lock only to add what arrived meanwhile and to swap.
                        old = _locked_view(root, name)
                        try:
                            fresh.execute("BEGIN IMMEDIATE")
                            progress[name] = _publish(root, evidence, fresh, policy, name)
                            fresh.close()
                            os.replace(temporary, target)
                        finally:
                            old.close()
                    finally:
                        fresh.close()
                finally:
                    _discard(temporary)
    finally:
        evidence.close()
    return progress


def rebuild_needed(root):
    """True when a published view has another policy or an older index; publication alone cannot fix either."""
    policy = load_policy(root)
    for name in policy["profiles"] if policy else ():
        path = _path(root, "authorized", name, "history.sqlite")
        if not path.exists():
            continue
        view = _connect(path)
        try:
            published = _meta(view, "policy", "")
            if published and (published != _digest(policy) or int(_meta(view, "index_version")) < work_memory.INDEX_VERSION):
                return True
        finally:
            view.close()
    return False


def search(root, *, agent, query="", limit=12, project="", exclude_session="", event_id="", work="", observed=False):
    if __package__:
        from .history_view import reader
    else:
        from history_view import reader

    try:
        with reader(root, agent, load_policy(root)) as view:
            return view.search(query=query, limit=limit, project=project, exclude_session=exclude_session,
                               event_id=event_id, work=work, observed=observed)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []


def alternatives(root, *, agent, cwd, work="", limit=12):
    """Read quarantined changes only from the reader's currently authorized source."""
    from .continuity import _project
    from .history_view import reader

    policy = load_policy(root)
    try:
        with reader(root, agent, policy) as view:
            project, _ = _project(policy, agent, canonical_cwd(root, policy, cwd), "")
            if project not in view.sources or not view.indexed:
                return []
            rows = view.db.execute(
                """SELECT e.*,n.work,n.kind AS review_reason FROM work_notes n JOIN events e USING(seq)
                   WHERE n.source_id=? AND e.source_id=n.source_id AND n.kind IN ('conflict','import-review')
                   AND (n.work=? OR ?='') AND NOT EXISTS(
                       SELECT 1 FROM events newer WHERE newer.message_key=e.message_key AND newer.seq>e.seq)
                   ORDER BY e.seq DESC LIMIT ?""",
                (project, work.casefold(), work, max(1, min(limit, 50))),
            )
            return [dict(row, kind=note[1]) for row in rows
                    if (note := work_memory.parse(row["text"], explicit=work_memory.explicit_note(row)))]
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []


def _withdrawal_key(source, agent, session):
    return "withdrawn:" + _digest([source, agent, session])


def retract(root, *, agent, cwd, session_id):
    """Append tombstones for a writer's session without deleting private evidence."""
    policy = load_policy(root)
    if not policy or not policy["agents"].get(agent, {}).get("capture") or not session_id:
        return {"status": "denied"}
    source = _source(policy, agent, canonical_cwd(root, policy, cwd))
    if source is None:
        return {"status": "denied"}
    path = _path(root, "private", "evidence.sqlite")
    if not path.exists():
        return {"status": "missing"}
    db = _connect(path, write=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        key = _withdrawal_key(source, agent, session_id)
        count = 0
        if not _meta(db, key, ""):
            turns = db.execute(
                """SELECT DISTINCT turn_id,role FROM events
                   WHERE source_id=? AND source_agent=? AND session_id=?""",
                (source, agent, session_id),
            ).fetchall()
            if not turns:
                return {"status": "missing"}
            for turn, role in turns:
                _record(db, source=source, agent=agent, session_id=session_id,
                        turn_id=turn, role=role, text=WITHDRAWN, withdraw=True)
            count = len(turns)
            _set_meta(db, key, "1")
        if load_policy(root) != policy:
            raise ValueError("continuity_policy_changed")
        db.commit()
    finally:
        db.close()
    result = {"status": "retracted", "events": count}
    try:
        publish_pending(root)
    except (OSError, ValueError, sqlite3.Error):
        # The withdrawal is committed; the caller must still withdraw the graph facts.
        result["reason"] = "publication_pending"
    return result
