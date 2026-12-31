"""Read-only views of Agam's files for the web UI."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time

from agam import paths
from agam.cli_common import _home, _hook_commands

PAGE_SIZE = 100
NAMES = {"claude": "Claude Code", "cursor": "Cursor", "codex": "Codex"}
_RUN = re.compile(
    r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\] (queue-empty|drain-done|no-invoker)\b"
)
# The first entry of a day shares the day's header line; later ones use "###".
_DAY = re.compile(r"^## (\d{4}-\d\d-\d\d)(?: \| (.+) \| (\d\d:\d\d)\S*)?\s*$")
_ENTRY = re.compile(r"^### (\d\d:\d\d)\S* \| (.+?)\s*$")


class Unavailable(RuntimeError):
    """A source the page needs is missing or unreadable."""


_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


def _cached(name: str, seconds: float, read: Callable[[], object]):
    """Keep hashing and subprocess probes off the per-request path."""
    with _cache_lock:
        held = _cache.get(name)
        if held is None or time.monotonic() - held[0] >= seconds:
            held = (time.monotonic(), read())
            _cache[name] = held
        return held[1]


def _seconds(value: object) -> float | None:
    """Graph rows hold epoch seconds or ISO text, depending on their writer."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _tail(path: Path, limit: int = 256 * 1024) -> list[str]:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - limit))
            lines = stream.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return lines[1:] if size > limit else lines


# -- memory ------------------------------------------------------------------

def _graph() -> sqlite3.Connection:
    path = paths.kg_path()
    if not path.is_file():
        raise Unavailable("graph_missing")
    try:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2
        )
        connection.execute("PRAGMA query_only=ON")
        connection.execute("SELECT 1 FROM entities LIMIT 1").fetchone()
    except sqlite3.Error:
        raise Unavailable("graph_unreadable") from None
    connection.row_factory = sqlite3.Row
    return connection


_COLUMNS = """
    e.id, e.name, e.type, e.description, e.updated,
    (SELECT value FROM properties WHERE entity_id=e.id AND key='source-agent') AS agent,
    EXISTS(SELECT 1 FROM properties WHERE entity_id=e.id AND key='status'
           AND value='obsolete') AS retired
"""


def _entity(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": row["id"],
        "name": row["name"],
        "type": row["type"],
        "description": row["description"] or "",
        "updated": _seconds(row["updated"]),
        "agent": NAMES.get(row["agent"], row["agent"]),
        "retired": bool(row["retired"]),
    }


def memory(params: dict[str, str]) -> dict[str, object]:
    where, values = ["1"], []
    for word in params.get("q", "").split()[:8]:
        escaped = re.sub(r"([\\%_])", r"\\\1", word)
        where.append("(e.name LIKE ? ESCAPE '\\' OR e.description LIKE ? ESCAPE '\\')")
        values += [f"%{escaped}%"] * 2
    if params.get("type"):
        where.append("e.type=?")
        values.append(params["type"])
    offset = int(params["offset"]) if params.get("offset", "").isdecimal() else 0
    limit = int(params["limit"]) if params.get("limit", "").isdecimal() else 0
    condition = " AND ".join(where)
    with closing(_graph()) as graph:
        total = graph.execute(
            f"SELECT COUNT(*) FROM entities e WHERE {condition}", values
        ).fetchone()[0]
        rows = graph.execute(
            f"SELECT {_COLUMNS} FROM entities e WHERE {condition} "
            "ORDER BY e.updated DESC, e.id DESC LIMIT ? OFFSET ?",
            [*values, max(PAGE_SIZE, min(limit, 2000)), min(offset, 10**9)],
        ).fetchall()
        types = graph.execute(
            "SELECT type, COUNT(*) FROM entities GROUP BY type ORDER BY 2 DESC, 1"
        ).fetchall()
    return {
        "total": total,
        "items": [_entity(row) for row in rows],
        "types": [{"name": row[0], "count": row[1]} for row in types],
    }


def memory_item(params: dict[str, str]) -> dict[str, object] | None:
    if not params.get("id", "").isdecimal() or len(params["id"]) > 18:
        return None
    number = int(params["id"])
    with closing(_graph()) as graph:
        row = graph.execute(
            f"SELECT {_COLUMNS}, e.created FROM entities e WHERE e.id=?", (number,)
        ).fetchone()
        if row is None:
            return None
        links = graph.execute(
            "SELECT r.relation, 1 AS outgoing, o.id, o.name, o.type "
            "FROM relationships r JOIN entities o ON o.id=r.target_id WHERE r.source_id=? "
            "UNION ALL "
            "SELECT r.relation, 0, o.id, o.name, o.type "
            "FROM relationships r JOIN entities o ON o.id=r.source_id WHERE r.target_id=? "
            "ORDER BY 1, 4 LIMIT 200",
            (number, number),
        ).fetchall()
        properties = graph.execute(
            "SELECT key, value FROM properties WHERE entity_id=? "
            "AND key NOT IN ('source-agent', 'status') ORDER BY key",
            (number,),
        ).fetchall()
    return {
        **_entity(row),
        "created": _seconds(row["created"]),
        "links": [{**dict(link), "outgoing": bool(link["outgoing"])} for link in links],
        "properties": [dict(item) for item in properties],
    }


GRAPH_NODES = 300


def graph(params: dict[str, str]) -> dict[str, object]:
    """Return the most connected memories, always with the chosen one."""
    chosen = params.get("item", "")
    chosen_id = int(chosen) if chosen.isdecimal() and len(chosen) <= 18 else -1
    with closing(_graph()) as connection:
        total = connection.execute(
            "SELECT COUNT(*) FROM (SELECT source_id FROM relationships WHERE source_id<>target_id "
            "UNION SELECT target_id FROM relationships WHERE source_id<>target_id)"
        ).fetchone()[0]
        nodes = connection.execute(
            "SELECT e.id, e.name, e.type, d.degree FROM ("
            " SELECT id, COUNT(*) AS degree FROM ("
            "  SELECT source_id AS id FROM relationships WHERE source_id<>target_id"
            "  UNION ALL SELECT target_id FROM relationships WHERE source_id<>target_id"
            " ) GROUP BY id) d JOIN entities e ON e.id=d.id "
            "ORDER BY e.id=? DESC, d.degree DESC, e.id LIMIT ?",
            (chosen_id, GRAPH_NODES),
        ).fetchall()
        kept = [row["id"] for row in nodes]
        marks = ",".join("?" * len(kept))
        edges = connection.execute(
            "SELECT DISTINCT min(source_id,target_id), max(source_id,target_id) "
            f"FROM relationships WHERE source_id<>target_id AND source_id IN ({marks}) "
            f"AND target_id IN ({marks})",
            (*kept, *kept),
        ).fetchall()
    # A stable order keeps the drawing the same when the selection changes.
    return {
        "total": total,
        "nodes": sorted((dict(row) for row in nodes), key=lambda node: node["id"]),
        "edges": sorted(tuple(row) for row in edges),
    }


# -- sessions ----------------------------------------------------------------

def _queued(folder: str) -> list[dict[str, object]]:
    found = []
    for path in sorted((paths.data_home() / folder).glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            modified = path.stat().st_mtime
        except (OSError, ValueError):
            entry, modified = {}, None
        if not isinstance(entry, dict):
            entry = {}
        agent = str(entry.get("agent") or "")
        found.append(
            {
                "id": str(entry.get("session_id") or path.stem),
                "agent": NAMES.get(agent, agent),
                "folder": str(entry.get("cwd") or ""),
                "at": _seconds(entry.get("ts")) or modified,
            }
        )
    return sorted(found, key=lambda item: item["at"] or 0, reverse=True)


def _work_log(limit: int) -> list[dict[str, object]]:
    path = Path(os.environ.get("AGAM_WORK_LOG") or paths.data_home() / "work-log.md")
    entries: list[dict[str, object]] = []
    day, current = "", None
    for line in _tail(path):
        if match := _DAY.match(line):
            day, current = match[1], None
            if match[2]:
                current = {"day": day, "time": match[3], "project": match[2], "text": ""}
                entries.append(current)
        elif (match := _ENTRY.match(line)) and day:
            current = {"day": day, "time": match[1], "project": match[2], "text": ""}
            entries.append(current)
        elif current is not None and line.strip() != "---":
            current["text"] += line + "\n"
    for entry in entries:
        entry["text"] = str(entry["text"]).strip()
    return entries[-limit:][::-1]


def sessions(_params: dict[str, str]) -> dict[str, object]:
    return {
        "failed": _queued("queue-errors")[:PAGE_SIZE],
        "waiting": _queued("queue")[:PAGE_SIZE],
        "log": _work_log(60),
    }


# -- vaults ------------------------------------------------------------------

def _read_reviews() -> list[dict[str, object]]:
    from agam.review_queue import ReviewQueue, ReviewQueueError

    pointer = paths.sealed_knowledge_dir() / "review-active.json"
    # Without a pointer, discover() finds the run through the active manifest.
    if pointer.is_symlink():
        raise Unavailable("reviews_unreadable")
    has_pointer = pointer.exists()
    if not has_pointer and not (paths.scopes_dir() / "active.json").exists():
        return []
    try:
        queue = ReviewQueue.discover(paths.data_home())
    except ReviewQueueError as exc:
        if not has_pointer and str(exc) in {
            "active_manifest_unavailable",
            "review_provenance_unavailable",
            "sealed_review_run_unavailable",
        }:
            return []
        raise Unavailable("reviews_unreadable") from None
    except (OSError, sqlite3.Error):
        raise Unavailable("reviews_unreadable") from None
    # Never send sealed content in a list response. The operator can reveal
    # an individual entry in the terminal's Reviews screen.
    try:
        with closing(queue._connect()) as staging:
            rows = staging.execute(
                "SELECT opaque_id, reason_code, failed FROM agam_classifications "
                "WHERE privacy='REVIEW' AND kind='REVIEW' ORDER BY classified_at, opaque_id"
            ).fetchall()
    except (OSError, sqlite3.Error):
        raise Unavailable("reviews_unreadable") from None
    return [
        {"id": row[0], "reason": row[1].replace("_", " "), "failed": bool(row[2])}
        for row in rows
    ]


def _reviews() -> list[dict[str, object]] | None:
    def read():
        try:
            return _read_reviews()
        except Unavailable:
            return None

    return _cached("reviews", 60, read)


def vaults(_params: dict[str, str]) -> dict[str, object]:
    from agam.vault_registry import RegistryError, load_registry
    from agam.vaults import VaultAccessError, VaultCatalog

    root = paths.scopes_dir()
    reviews = _reviews()
    result: dict[str, object] = {
        "vaults": [],
        "published": False,
        "reviews": reviews or [],
        "reviews_readable": reviews is not None,
    }
    if not (root / "registry.json").exists():
        return result
    try:
        registry = load_registry(root / "registry.json")
        # Only Codex recall is limited by vaults; the others read the whole graph.
        summaries = VaultCatalog(root, agent="codex").summaries()
    except (RegistryError, VaultAccessError):
        raise Unavailable("registry_unreadable") from None
    # The catalog reports version "-" until a manifest is active.
    result["published"] = any(item.version != "-" for item in summaries)
    counts = {item.scope: item.entities for item in summaries}
    readable = {item.scope for item in summaries if item.readable}
    result["vaults"] = [
        {
            "name": vault.name,
            "entities": counts.get(vault.id) if result["published"] else None,
            "archived": not vault.active,
            "readable": vault.id in readable,
        }
        for vault in registry.vaults
    ]
    return result


# -- health ------------------------------------------------------------------

def _wiring(home: Path) -> dict[str, bool]:
    specs = {
        "claude": (home / ".claude/settings.json", home / ".claude/hooks",
                   ("graph_recall.py", "graph_update.py", "session_close.py")),
        "cursor": (home / ".cursor/hooks.json", home / ".cursor/hooks",
                   ("cursor_stop.py", "cursor_session_end.py")),
        "codex": (home / ".codex/hooks.json", home / ".codex/hooks/agam",
                  ("graph_recall.py", "scope_guard.py")),
    }
    return {agent: _registered(*spec) for agent, spec in specs.items()}


def _registered(config: Path, hooks: Path, names: tuple[str, ...]) -> bool:
    """Apply the same rule as `agam doctor`: every hook exists and is registered."""
    if not config.exists():
        return False
    try:
        commands = _hook_commands(config)
    except (OSError, TypeError, ValueError, AttributeError):
        return False
    return all(
        (hooks / name).exists() and any(str(hooks / name) in command for command in commands)
        for name in names
    )


def _scheduler() -> tuple[bool | None, str]:
    """Return (running, command that starts it)."""
    if sys.platform == "linux":
        from agam import linux_watchdog

        return linux_watchdog.health(_home())[0], linux_watchdog.ENABLE
    if sys.platform != "darwin":
        return None, ""
    plist = _home() / "Library/LaunchAgents/com.agam.watchdog.plist"
    fix = f"launchctl bootstrap gui/{os.getuid()} {plist}"
    if not plist.exists():
        return False, "uv run agam init"
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/com.agam.watchdog"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, fix
    return result.returncode == 0, fix


def _last_run() -> tuple[float | None, bool]:
    """Return the last completed run, and whether newer runs found no agent CLI."""
    blocked = False
    for line in reversed(_tail(paths.data_home() / "logs" / "watchdog.log")):
        if not (match := _RUN.match(line)):
            continue
        if match[2] != "no-invoker":
            return _seconds(match[1]), blocked
        blocked = True
    return None, blocked


def health(_params: dict[str, str]) -> dict[str, object]:
    running, fix = _cached("scheduler", 20, _scheduler)
    wiring = _wiring(_home())
    count = None
    try:
        with closing(_graph()) as graph:
            count = graph.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        memory_state = "ok"
    except Unavailable as exc:
        memory_state = str(exc)
    except sqlite3.Error:
        memory_state = "graph_unreadable"
    last_run, blocked = _last_run()
    return {
        "memory": {"state": memory_state, "count": count, "path": str(paths.kg_path())},
        "sync": {"running": running, "fix": fix, "last_run": last_run, "blocked": blocked},
        "agents": [
            {
                "name": NAMES[agent],
                "connected": wired,
                "fix": f"uv run agam init --target {agent}",
            }
            for agent, wired in wiring.items()
        ],
    }


# -- home --------------------------------------------------------------------

def home(_params: dict[str, str]) -> dict[str, object]:
    state = health({})
    reviews = _reviews()
    recent: list = []
    if state["memory"]["state"] == "ok":
        try:
            recent = memory({})["items"][:8]
        except sqlite3.Error:
            state["memory"].update(state="graph_unreadable", count=None)
    page = {
        "health": state,
        "failed": len(_queued("queue-errors")),
        "waiting": len(_queued("queue")),
        "reviews": len(reviews) if reviews is not None else None,
        "recent": recent,
        "log": _work_log(5),
    }
    # Only the server operator can choose a history reader and project.
    root = os.environ.get("AGAM_HISTORY_ROOT")
    cwd = os.environ.get("AGAM_HISTORY_CWD")
    agent = os.environ.get("AGAM_HISTORY_AGENT")
    if root and cwd and agent and os.path.isabs(root) and os.path.isabs(cwd):
        from agam.effectiveness import dashboard

        page["effectiveness"] = dashboard(root, agent=agent, cwd=cwd)
    return page


READERS: dict[str, Callable[[dict[str, str]], dict[str, object] | None]] = {
    "home": home,
    "memory": memory,
    "memory/item": memory_item,
    "graph": graph,
    "sessions": sessions,
    "vaults": vaults,
    "health": health,
}
