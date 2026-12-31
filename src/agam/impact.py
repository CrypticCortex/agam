"""Operator-only, read-only review of a withdrawal against today's published copies."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import knowledge_scopes, paths
from .cli_common import _operator_allowed
from .knowledge_classifier import _strip_privacy_prefix
from .tools import graph_sources

# Compare only the fields a session withdrawal can restore. No private wording,
# per-session identifiers, or new mapping file is needed in a published vault.
_FACT = """SELECT e.id,e.name,e.type,e.description,status.value,author.value,severity.value
           FROM entities e
           LEFT JOIN properties status ON status.entity_id=e.id AND status.key='status'
           LEFT JOIN properties author ON author.entity_id=e.id AND author.key='source-agent'
           LEFT JOIN properties severity ON severity.entity_id=e.id AND severity.key='severity'"""


def _compare(root, current):
    """Materialization preserves entity IDs. Require a matching name as well."""
    manifest = knowledge_scopes.load_active_manifest(scope_root=root)
    if not manifest:
        return ("unknown" if os.path.lexists(root / "active.json") else "unpublished"), None, {}
    matches = {}
    for scope, store in manifest["stores"].items():
        path = knowledge_scopes.resolve_scope_db(scope, manifest, scope_root=root)
        data = knowledge_scopes._read_regular_file(path, limit=128 * 1024**2) if path else None
        if not data or hashlib.sha256(data).hexdigest() != store["sha256"]:
            return "unknown", manifest["version"], {}
        with closing(sqlite3.connect(":memory:")) as db:
            if not hasattr(db, "deserialize"):
                return "unknown", manifest["version"], {}
            db.deserialize(data)
            db.execute("PRAGMA query_only=ON")
            for original in current:
                key, name = original[:2]
                rows = db.execute(_FACT + " WHERE e.id=? OR e.name=?", (key, name)).fetchall()
                if not rows:
                    continue
                if key in matches or len(rows) != 1 or rows[0][:2] != (key, name):
                    matches[key] = {"publication": "unknown"}
                else:
                    # Compare the classified projection to what republishing the
                    # current private wording into this same store would yield.
                    rendered = f"[VAULT:{scope}] {_strip_privacy_prefix(original[3])}".rstrip()
                    expected = (*original[:3], rendered, *original[4:])
                    same = rows[0] == expected or rows[0] == original
                    matches[key] = {"publication": "matches" if same else "stale", "vault_id": scope}
    if manifest != knowledge_scopes.load_active_manifest(scope_root=root):
        return "unknown", None, {}
    return "verified", manifest["version"], matches


def _markdown(db, source):
    tracked = graph_sources.has_table(db, "markdown_versions")
    home = paths.identity_dir()
    memory = Path(os.environ.get("AGAM_MEMORY_DIR", str(home / "memory")))
    rows = db.execute("SELECT file,title FROM markdown_sources WHERE agent=? AND session_id=? ORDER BY file,title",
                      source)
    reviewed = []
    for file, title in rows:
        path = None
        if file in ("AGAM.md", "THISAI.md"):
            path = home / file
        elif re.fullmatch(r"memory/[A-Za-z0-9][A-Za-z0-9_.-]{0,180}\.md", file):
            path = memory / Path(file).name
        revision = "unknown"
        if path and tracked and not path.parent.is_symlink():
            location = hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()
            digest = db.execute(
                "SELECT sha256 FROM markdown_versions WHERE agent=? AND session_id=? AND file=? AND location=?",
                (*source, file, location),
            ).fetchone()
            if digest and digest[0]:
                actual = knowledge_scopes._sha256_file(path)
                if actual:
                    revision = "unchanged" if digest[0] == actual else "changed"
                elif not os.path.lexists(path):
                    revision = "missing"
        reviewed.append({"file": file, "title": title, "revision": revision, "review": True})
    return reviewed


def report(kg: Path, agent: str, session_id: str) -> dict:
    """A bad publication must never undo a withdrawal or be mistaken for a clean one."""
    if not _operator_allowed():
        return {"status": "denied"}
    source = graph_sources.known_source(agent, session_id)
    if not source or not kg.is_file():
        return {"status": "unavailable"}
    with closing(sqlite3.connect(kg.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not graph_sources.is_withdrawn(db, source):
            return {"status": "not_withdrawn"}
        effects = {}
        if graph_sources.has_table(db, "withdrawal_effects"):
            effects = dict(db.execute(
                "SELECT entity_id,effect FROM withdrawal_effects WHERE agent=? AND session_id=?", source))
        current = db.execute(_FACT + """ JOIN fact_sources f ON e.id=f.entity_id
            WHERE f.agent=? AND f.session_id=? AND f.withdrawn_at IS NOT NULL ORDER BY e.name""",
            source).fetchall() if graph_sources.has_table(db, "entities") else []
        markdown = _markdown(db, source)
        edges = graph_sources.relationships_for_review(db, source)
    try:
        publication, version, matches = _compare(paths.scopes_dir(), current)
    except (OSError, ValueError, sqlite3.Error):
        publication, version, matches = "unknown", None, {}
    default = {"publication": "absent" if publication == "verified" else publication}
    facts = [{"name": row[1], "effect": effects.get(row[0], "unknown"), **matches.get(row[0], default)}
             for row in current]
    return {"status": "ok", "publication": publication, "version": version, "facts": facts,
            "markdown": markdown, "relationships_for_review": edges}
