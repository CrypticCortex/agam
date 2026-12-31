#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# ///
"""Mechanical merger for Agam sync proposals. Writes .bak before every edit.
Refuses on structural mismatch (missing expected section headers)."""

import hashlib
import json
import shutil
import sys
import os
import pathlib
import re
import sqlite3
import stat
import tempfile
from datetime import date

if __package__:
    from .graph_sources import claim_markdown, ensure_tables, is_withdrawn, known_source, release_markdown
    from .knowledge_graph import normalize_name, observe_entity
else:
    # Standalone scripts are installed together in the agent's tools directory.
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from graph_sources import claim_markdown, ensure_tables, is_withdrawn, known_source, release_markdown
    from knowledge_graph import normalize_name, observe_entity


AGAM_HOME = pathlib.Path(
    os.environ.get("AGAM_HOME", os.path.expanduser("~/.claude/agam"))
)

# Which agent's session produced these proposals (claude | cursor | unknown).
# Stamped onto lesson/insight/correction bodies + the SUVADU audit trail so a
# shared brain records provenance.
SOURCE_AGENT = os.environ.get("AGAM_SOURCE_AGENT", "unknown")
# The session, so that withdrawing it can find what these proposals wrote.
SOURCE_SESSION = os.environ.get("AGAM_SOURCE_SESSION", "")


def _agent_suffix() -> str:
    return f" (via {SOURCE_AGENT})" if SOURCE_AGENT and SOURCE_AGENT != "unknown" else ""


def _agent_tag() -> str:
    return f" [{SOURCE_AGENT}]" if SOURCE_AGENT and SOURCE_AGENT != "unknown" else ""
# Memory dir lives under the projects directory's per-CWD slug, e.g.
# ``~/.claude/projects/-home-alice-coding-foo/memory/``. Claude Code creates
# the slug itself per active CWD; if not yet present we fall back to a
# generic ``$AGAM_HOME/memory`` so apply-proposals never tries to write into
# a path that hard-codes the username.
AGAM_MEMORY_DIR = pathlib.Path(
    os.environ.get(
        "AGAM_MEMORY_DIR",
        str(AGAM_HOME / "memory"),
    )
)


class ApplyError(Exception):
    pass


def _backup(path: pathlib.Path) -> pathlib.Path:
    bak = pathlib.Path(str(path) + ".bak")
    shutil.copy2(path, bak)
    return bak


def _restore(path: pathlib.Path) -> None:
    bak = pathlib.Path(str(path) + ".bak")
    if bak.exists():
        shutil.copy2(bak, path)


def _today_iso() -> str:
    return date.today().isoformat()


def _append_thisai_project(thisai_text: str, project_name: str, note: str, today: str) -> str:
    # Try exact "### {name}" header first, then fall back to a substring match so sonnet
    # proposing "Cognitive Infrastructure" can find "### Build Cognitive Infrastructure"
    # (sonnet doesn't always spell the heading exactly). Both patterns match the body
    # until the next `### ` or `## `.
    exact = re.compile(
        rf"(^### {re.escape(project_name)}\b[^\n]*\n)(.*?)(?=^### |^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    m = exact.search(thisai_text)
    if not m:
        fuzzy = re.compile(
            rf"(^### [^\n]*{re.escape(project_name)}[^\n]*\n)(.*?)(?=^### |^## |\Z)",
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        m = fuzzy.search(thisai_text)
    if not m:
        raise ApplyError(f"project section not found in THISAI.md: {project_name}")
    header, body = m.group(1), m.group(2)
    new_bullet = f"- {today}: {note}"
    if any(line.strip() == new_bullet for line in body.splitlines()):
        return thisai_text
    body_stripped = body.rstrip("\n")
    new_body = body_stripped + "\n" + new_bullet + "\n\n"
    return thisai_text[: m.start()] + header + new_body + thisai_text[m.end():]


def _append_lesson(agam_text: str, lesson_body: str) -> str:
    # Append under the last existing lesson subsection if present,
    # otherwise directly under "## What I've Learned".
    subsection_re = re.compile(r"^### [^\n]*Lessons[^\n]*\n(.*?)(?=^### |^## |\Z)", re.MULTILINE | re.DOTALL)
    matches = list(subsection_re.finditer(agam_text))
    insertion = lesson_body.strip() + "\n\n"
    if matches:
        m = matches[-1]
        before = agam_text[: m.end()].rstrip("\n")
        after = agam_text[m.end():]
        return before + "\n\n" + insertion + after
    return agam_text.rstrip("\n") + "\n\n" + insertion


def _append_insight_or_correction(agam_text: str, body: str) -> str:
    return agam_text.rstrip("\n") + "\n\n" + body.strip() + "\n"


def _write_memory_file(memory_dir: pathlib.Path, filename: str, mem_type: str, description: str, content: str) -> pathlib.Path:
    if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,180}\.md", filename):
        raise ApplyError("invalid memory filename")
    if not all(isinstance(value, str) for value in (mem_type, description, content)):
        raise ApplyError("invalid memory content")
    memory_dir = pathlib.Path(memory_dir).absolute()
    target = memory_dir / filename
    if memory_dir.is_symlink() or target.is_symlink():
        raise ApplyError("unsafe memory destination")
    if target.exists() and not target.is_file():
        raise ApplyError("unsafe memory destination")
    memory_dir.mkdir(parents=True, exist_ok=True)
    name = filename.removesuffix(".md")
    frontmatter = (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"type: {mem_type}\n"
        "---\n\n"
        f"{content.strip()}\n"
    )
    descriptor, temporary = tempfile.mkstemp(prefix=".memory-", dir=memory_dir)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(frontmatter)
        handle.flush()
        os.fsync(handle.fileno())
    if memory_dir.is_symlink() or target.is_symlink():
        raise ApplyError("unsafe memory destination")
    os.replace(temporary, target)
    return target


def _append_suvadu(suvadu_path: pathlib.Path, lines: list[str]) -> None:
    if not lines:
        return
    with open(suvadu_path, "a") as f:
        for line in lines:
            f.write(line.rstrip() + "\n")


def _apply_obsolete(kg_path: pathlib.Path, name: str, reason: str = "", *, conn=None) -> bool:
    """Mark a KG entity ``status=obsolete`` if it exists.

    Returns True when the entity was found + updated, False otherwise.
    Idempotent; safe to call multiple times on the same entity.
    Reuses a supplied transaction.
    """
    from datetime import datetime, timezone

    own_conn = conn is None
    if own_conn:
        if not kg_path.exists():
            return False
        conn = sqlite3.connect(str(kg_path), timeout=5)
    normalized = normalize_name(name)
    try:
        row = conn.execute(
            "SELECT id FROM entities WHERE name = ? LIMIT 1",
            (normalized,),
        ).fetchone()
        if not row:
            return False
        eid = row[0]
        # Never replace an operator's closure with one we could later undo.
        if conn.execute(
            "SELECT 1 FROM properties WHERE entity_id=? AND key='status' AND value='obsolete'",
            (eid,),
        ).fetchone():
            return False
        ts = datetime.now(timezone.utc).isoformat()
        ensure_tables(conn)
        conn.execute("INSERT OR REPLACE INTO proposal_closures VALUES(?,?)", (eid, ts))
        for key, value in (
            ("status", "obsolete"),
            ("obsoleted-at", ts),
            ("obsolete-reason", reason or ""),
        ):
            if not value and key == "obsolete-reason":
                continue
            conn.execute(
                "INSERT INTO properties (entity_id, key, value, updated) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(entity_id, key) DO UPDATE SET "
                "value=excluded.value, updated=excluded.updated",
                (eid, key, value, ts),
            )
        if own_conn:
            conn.commit()
        return True
    finally:
        if own_conn:
            conn.close()


def _normalize_name(name: str) -> str:
    """Slugify a lesson title into a stable kebab-case entity name."""
    return re.sub(r"[^a-z0-9]+", "-", normalize_name(name)).strip("-")[:60]


def _write_lesson_entities(kg_path: pathlib.Path, items: list, etype: str,
                           agent: str, today: str, *, conn=None, source=None) -> int:
    """Upsert attributed lessons and refresh their search indexes; reuse a supplied transaction."""
    if not items:
        return 0
    own_conn = conn is None
    if own_conn:
        if not kg_path.exists():
            return 0
        try:
            conn = sqlite3.connect(str(kg_path), timeout=10)
        except sqlite3.Error:
            return 0
    n = 0
    try:
        for item in items:
            title = (item.get("title") or "").strip()
            body = (item.get("body") or "").strip()
            if not title:
                continue
            name = _normalize_name(title)
            if not name:
                continue
            severity = (item.get("severity") or "medium").strip()
            try:
                eid = observe_entity(conn, name, etype, body[:500], today, source=source, severity=severity)
                for k, v in (("source-agent", agent), ("severity", severity)):
                    if v and v != "unknown":
                        conn.execute(
                            "INSERT OR REPLACE INTO properties (entity_id, key, value, updated) "
                            "VALUES (?, ?, ?, ?)",
                            (eid, k, v, today),
                        )
                n += 1
            except sqlite3.Error:
                continue
        if own_conn:
            conn.commit()
    finally:
        if own_conn:
            conn.close()
    return n


def _markdown_entry(kind: str, item: dict) -> tuple[str, str]:
    """Name one Markdown change as (file, title) for `agam kg retract`."""
    if kind == "memory":
        return f"memory/{item.get('filename')}", str(item.get("description") or item.get("filename"))
    if kind.startswith("thisai_"):
        return "THISAI.md", str(item.get("name"))
    return "AGAM.md", str(item.get("title") or item.get("body") or "")[:200]


def _open_graph(path: pathlib.Path):
    """Start the batch's transaction, or None when the graph is unusable."""
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=10)
        conn.execute("BEGIN IMMEDIATE")
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        return None


def _track_markdown(db, source, written, agam_md, thisai_md, memory_dir):
    """Keep one file digest per source for read-only review after a withdrawal."""
    db.execute("""CREATE TABLE IF NOT EXISTS markdown_versions(
        agent TEXT, session_id TEXT, file TEXT, location TEXT, sha256 TEXT,
        PRIMARY KEY(agent,session_id,file))""")
    for name in {name for name, _ in written}:
        path = {"AGAM.md": agam_md, "THISAI.md": thisai_md}.get(name)
        if path is None:
            path = memory_dir / pathlib.Path(name).name
        location = hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()
        digest = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            pass  # Missing review metadata must not roll back a successful write.
        db.execute("INSERT OR REPLACE INTO markdown_versions VALUES(?,?,?,?,?)",
                   (*source, name, location, digest))


def apply_proposals(proposals: dict, *, agam_md: pathlib.Path, thisai_md: pathlib.Path,
                    suvadu_md: pathlib.Path, memory_dir: pathlib.Path,
                    kg_path: pathlib.Path | None = None,
                    today: str | None = None) -> dict:
    today = today or _today_iso()
    applied = {"projects": 0, "goals": 0, "memory": 0, "lessons": 0,
               "corrections": 0, "insights": 0, "obsoleted": 0}
    suvadu_lines: list[str] = []

    learning_types = {
        "lesson": _append_lesson,
        "insight": _append_insight_or_correction,
        "correction": _append_insight_or_correction,
    }
    needs_agam = any(proposals.get(kind) for kind in learning_types)
    needs_thisai = bool(proposals.get("thisai_projects") or proposals.get("thisai_goals"))

    if needs_agam:
        agam_text = agam_md.read_text()
        if "## What I've Learned" not in agam_text:
            raise ApplyError("AGAM.md missing '## What I've Learned' section")

    env_kg = os.environ.get("AGAM_KG_PATH")
    # Mirror lessons only when the caller or worker explicitly supplied a graph.
    # Obsoletion and the withdrawal check also use the default location. Never
    # derive it from agam_md: that can land on a test fixture's parent directory.
    lesson_kg = kg_path or (pathlib.Path(env_kg) if env_kg else None)
    graph = lesson_kg or pathlib.Path(os.path.expanduser("~/.agam/knowledge/graph.db"))
    obsoletes = proposals.get("obsolete", [])
    if not isinstance(obsoletes, list):
        obsoletes = []
    source = known_source(SOURCE_AGENT, SOURCE_SESSION)
    claimed: list[tuple[str, str]] = []
    written: set[tuple[str, str]] = set()
    conn = None
    if graph.exists():
        if source:
            entries = [
                _markdown_entry(kind, item)
                for kind in ("thisai_projects", "thisai_goals", "memory", *learning_types)
                for item in proposals.get(kind, [])
            ]
            try:
                claimed = claim_markdown(graph, source, entries)
            except sqlite3.Error as error:
                # Nothing is written yet, so the watchdog can retry the batch.
                raise ApplyError(f"cannot check whether the session was withdrawn: {error}") from error
            if claimed is None:
                return {**applied, "refused": "source-withdrawn"}
        if source or obsoletes or (needs_agam and lesson_kg):
            conn = _open_graph(graph)
        # Holding the write lock from here keeps a withdrawal out until commit.
        if source and conn is None:
            raise ApplyError("cannot check whether the session was withdrawn: graph is unavailable")
        if is_withdrawn(conn, source):
            conn.close()
            return {**applied, "refused": "source-withdrawn"}

    touched: list[pathlib.Path] = []
    errors = []
    try:
        for needed, path in ((needs_thisai, thisai_md), (needs_agam, agam_md)):
            if needed:
                _backup(path)
                touched.append(path)

        if needs_thisai:
            text = thisai_md.read_text()
            for kind in ("project", "goal"):
                for item in proposals.get(f"thisai_{kind}s", []):
                    name, note = item["name"], item["note"]
                    try:
                        updated = _append_thisai_project(text, name, note, today)
                    except ApplyError as error:
                        errors.append(f"thisai_{kind} '{name}': {error}")
                        continue
                    if text != updated:
                        text = updated
                        applied[f"{kind}s"] += 1
                        written.add(_markdown_entry(f"thisai_{kind}s", item))
                        suvadu_lines.append(f"{today} | THISAI.md | {name} -- {note}")
            thisai_md.write_text(text)

        for m in proposals.get("memory", []):
            try:
                _write_memory_file(memory_dir, m["filename"], m["type"], m.get("description", ""), m["content"])
                applied["memory"] += 1
                written.add(_markdown_entry("memory", m))
                suvadu_lines.append(f"{today} | memory/{m['filename']} | {m.get('description', '')}")
            except (ApplyError, OSError, KeyError) as e:
                errors.append(f"memory '{m.get('filename')}': {e}")

        if needs_agam:
            for kind, append in learning_types.items():
                for item in proposals.get(kind, []):
                    agam_text = append(agam_text, item["body"].rstrip() + _agent_suffix())
                    applied[f"{kind}s"] += 1
                    written.add(_markdown_entry(kind, item))
                    suvadu_lines.append(
                        f"{today} | AGAM.md | Added {kind}: {item.get('title', '')}{_agent_tag()}"
                    )
            agam_md.write_text(agam_text)

            if lesson_kg is not None and conn is not None:
                for kind in learning_types:
                    _write_lesson_entities(
                        graph, proposals.get(kind, []), kind,
                        SOURCE_AGENT, today, conn=conn, source=source,
                    )

        # Each ``{"name": ..., "reason": ...}`` entry that matches an existing
        # entity gets ``status=obsolete``. Missing entities are silently skipped.
        if obsoletes:
            for ob in obsoletes:
                if not isinstance(ob, dict):
                    continue
                name = ob.get("name")
                if not name:
                    continue
                reason = ob.get("reason", "")
                try:
                    if _apply_obsolete(graph, name, reason, conn=conn):
                        applied["obsoleted"] += 1
                        suvadu_lines.append(
                            f"{today} | KG | Obsoleted entity: {name}"
                            + (f" -- {reason}" if reason else "")
                        )
                except Exception as e:  # noqa: BLE001 -- KG ops are best-effort
                    errors.append(f"obsolete '{name}': {e}")

        _append_suvadu(suvadu_md, suvadu_lines)
        if conn is not None:
            if source and written:
                _track_markdown(conn, source, written, agam_md, thisai_md, memory_dir)
            if claimed:
                release_markdown(conn, source, set(claimed) - written)
            conn.commit()
    except Exception:
        for t in touched:
            _restore(t)
        raise
    finally:
        if conn is not None:
            conn.close()

    if errors:
        applied["errors"] = errors
    return applied


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: apply_proposals.py <proposals.json>", file=sys.stderr)
        return 2
    props_path = pathlib.Path(argv[1])
    if not props_path.exists():
        print(f"proposals file not found: {props_path}", file=sys.stderr)
        return 2
    proposals = json.loads(props_path.read_text())
    try:
        applied = apply_proposals(
            proposals,
            agam_md=AGAM_HOME / "AGAM.md",
            thisai_md=AGAM_HOME / "THISAI.md",
            suvadu_md=AGAM_HOME / "SUVADU.md",
            memory_dir=AGAM_MEMORY_DIR,
        )
    except ApplyError as e:
        print(f"apply refused: {e}", file=sys.stderr)
        return 1
    print(json.dumps(applied))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
