"""Read-only change review using recorded relationships in the operator graph."""

import sqlite3
from collections import deque
from contextlib import closing
from pathlib import Path

from .cli_common import _operator_allowed
from .hooks.graph_recall import _SUPPORTED_EDGE, _current_entity, _hub_names
from .tools.graph_sources import has_table
from .tools.knowledge_graph import normalize_name

_DIRECTIONS = {"incoming": ("target_id", "source_id"), "outgoing": ("source_id", "target_id")}
_EVIDENCE = ("rationale", "decision", "file", "files", "path", "symbol", "test", "tests",
             "doc", "docs", "documentation", "url")
_FANOUT = 100


def _evidence(db, row, report):
    """Only quote recorded evidence. Never open paths or run test commands."""
    def quote(text, length):
        if text and len(text) > length:
            report["truncated"] = True
            return text[:length - 3] + "..."
        return text

    keys = ",".join("?" for _ in _EVIDENCE)
    props = db.execute(
        f"SELECT key,substr(value,1,513) FROM properties WHERE entity_id=? AND key IN ({keys}) ORDER BY key",
        (row["id"], *_EVIDENCE),
    )
    return {"name": row["name"], "type": row["type"], "description": quote(row["description"], 1024),
            "properties": {key: quote(value, 512) for key, value in props}}


def _walk(db, name, depth, limit, direction):
    current = _current_entity("e", allow_history=False)
    fields = "e.id,e.name,e.type,substr(e.description,1,1025) AS description"
    lookup = f"SELECT {fields} FROM entities e WHERE e.name=? COLLATE NOCASE {current}"
    root = db.execute(lookup, (name,)).fetchone() or db.execute(lookup, (normalize_name(name),)).fetchone()
    if not root:
        return {"status": "not_found"}

    support = _SUPPORTED_EDGE if has_table(db, "relationship_sources") else ""
    hubs = {hub.casefold() for hub in _hub_names()}
    directions = _DIRECTIONS if direction == "both" else (direction,)
    result = {"status": "ok", "dependencies": [], "truncated": False}
    result["root"] = _evidence(db, root, result)
    # Breadth first gives one shortest explanation per entity, even through cycles.
    seen = {root["id"]}
    queue = deque([(root, [])])
    while queue:
        node, path = queue.popleft()
        for way in directions:
            origin, other = _DIRECTIONS[way]
            cursor = db.execute(
                f"""SELECT {fields},r.relation,r.weight FROM relationships r
                    JOIN entities e ON e.id=r.{other}
                    WHERE r.{origin}=? {current} {support} ORDER BY r.id LIMIT ?""",
                (node["id"], _FANOUT + 1),
            )
            for index, row in enumerate(cursor):
                if index == _FANOUT:
                    result["truncated"] = True
                    break
                if row["id"] in seen or row["name"].casefold() in hubs:
                    continue
                if len(result["dependencies"]) == limit:
                    result["truncated"] = True
                    return result
                seen.add(row["id"])
                source, target = (row, node) if way == "incoming" else (node, row)
                step = {"source": source["name"], "target": target["name"], "relation": row["relation"],
                        "direction": way, "weight": row["weight"]}
                route = [*path, step]
                result["dependencies"].append({**_evidence(db, row, result), "depth": len(route), "path": route})
                if len(route) < depth:
                    queue.append((row, route))
    return result


def dependencies(path: Path, name: str, *, depth: int = 2, limit: int = 20, direction: str = "both") -> dict:
    """Traverse only the current graph in a single read transaction."""
    if not _operator_allowed():
        return {"status": "operator_required"}
    if not (1 <= depth <= 3 and 1 <= limit <= 50 and direction in ("both", *_DIRECTIONS)):
        raise ValueError("Invalid dependency bounds or direction")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            return _walk(db, name, depth, limit, direction)
    except (OSError, sqlite3.Error):
        return {"status": "unavailable"}
