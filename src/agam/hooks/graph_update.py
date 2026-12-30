#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# ///

"""
Stop hook: extracts new knowledge from the session transcript and updates
the knowledge graph. Runs silently -- never blocks session close.

Scan project paths, npm installs and research headings without calling a model.

Environment variables:
    AGAM_KG_PATH        Path to knowledge graph SQLite DB
                        (default: ~/.claude/knowledge/graph.db)
    AGAM_KG_DIR         Directory for KG sidecar caches (entity-names.txt,
                        vault-stale.marker). Defaults to the parent of
                        AGAM_KG_PATH.
    AGAM_SESSIONS_DIR   Directory holding Claude Code session jsonl files
                        (default: ~/.claude/projects)
    AGAM_KG_TOOL        Path to knowledge-graph.py CLI (used for concept-index
                        rebuild). Defaults to the bundled knowledge_graph.py.
    AGAM_VAULT_DIR      Obsidian vault directory. Used only for drift check.
                        (default: ~/claude-knowledge-vault)
"""

import json
import sys
import os
import re
import sqlite3
import glob
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

# PEP 723 installs place the graph helpers under tools/agam, the source tree
# keeps them directly under tools.
_tools = Path(__file__).resolve().parent.parent / "tools"
if (_tools / "agam" / "knowledge_graph.py").is_file():
    _tools = _tools / "agam"
if __package__:
    from ..tools import graph_receipts
    from ..tools.graph_sources import is_withdrawn, known_source
    from ..tools.knowledge_graph import normalize_name, now, observe_entity, refresh_cache
else:
    sys.path.insert(0, str(_tools))
    import graph_receipts
    from graph_sources import is_withdrawn, known_source
    from knowledge_graph import normalize_name, now, observe_entity, refresh_cache

DB_PATH = Path(
    os.environ.get("AGAM_KG_PATH", os.path.expanduser("~/.claude/knowledge/graph.db"))
)
_KG_DIR = Path(
    os.environ.get("AGAM_KG_DIR") or str(DB_PATH.parent)
)
NAMES_CACHE = _KG_DIR / "entity-names.txt"
VAULT_MARKER = _KG_DIR / "vault-stale.marker"
SESSIONS_DIR = Path(
    os.environ.get("AGAM_SESSIONS_DIR", os.path.expanduser("~/.claude/projects"))
)
KG_TOOL = Path(
    os.environ.get("AGAM_KG_TOOL", _tools / "knowledge_graph.py")
)
VAULT_DIR = Path(
    os.environ.get("AGAM_VAULT_DIR", os.path.expanduser("~/claude-knowledge-vault"))
)


def get_db():
    if not DB_PATH.exists():
        sys.exit(0)
    # 15s busy timeout (was 2s): a second writer -- e.g. the watchdog draining
    # while an interactive Stop hook writes -- waits for the WAL lock instead of
    # erroring out and dropping the enrichment.
    db = sqlite3.connect(str(DB_PATH), timeout=15)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def ensure_relation(db, source, relation, target_id):
    """Link to the observed entity only when the source already exists."""
    db.execute(
        """INSERT OR IGNORE INTO relationships(source_id,target_id,relation,weight,created)
           SELECT id,?,?,0.7,? FROM entities WHERE name=?""",
        (target_id, relation, now(), source),
    )


def set_prop(db, entity_id, key, value):
    db.execute(
        "INSERT OR REPLACE INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)",
        (entity_id, key, value, now()),
    )


def extract_projects_from_paths(transcript):
    """Extract project names from file paths in tool calls."""
    projects = set()

    # Match paths under the user's coding directory (host or in-container).
    # Host coding dir is env-configurable for v0 releaseability; defaults to ~/coding.
    host_coding = os.environ.get("AGAM_HOST_CODING_DIR", os.path.expanduser("~/coding"))
    host_pattern = re.escape(host_coding)
    for match in re.finditer(rf"(?:{host_pattern}|/workspaces/coding)/([a-zA-Z0-9_-]+)", transcript):
        name = match.group(1)
        if name not in {"node_modules", ".git", "dist", "build", "__pycache__", ".next"}:
            projects.add(name)

    return projects


def extract_npm_packages(transcript):
    """Extract npm package names from install commands."""
    packages = set()
    for match in re.finditer(r"npm (?:install|add|i)\s+(?:--save-dev\s+)?([a-zA-Z0-9@/_.-]+)", transcript):
        pkg = match.group(1)
        if not pkg.startswith("-"):
            packages.add(pkg)
    return packages


def extract_research_activity(transcript):
    """Extract research project metadata from /investigate-topic or /research usage."""
    projects = []
    today = datetime.now().strftime("%Y-%m-%d")

    # Match /investigate-topic output header (skill created 2026-04-13)
    for match in re.finditer(
        r"## Investigation: (.+?)\n\*\*Framework:\*\* (\w+)",
        transcript
    ):
        topic = match.group(1).strip()
        framework = match.group(2).strip().lower()
        slug = re.sub(r'[^a-zA-Z0-9-]', '-', topic.lower())[:50].strip('-')
        slug = re.sub(r'-+', '-', slug)
        projects.append({
            'slug': f"research-{today}-{slug}",
            'topic': topic,
            'framework': framework,
            'date': today,
        })

    # Match /research output header (depth can be multi-word like "Deep Investigation")
    for match in re.finditer(
        r"## Research: (.+?)\n\*\*Depth:\*\* ([^|*\n]+?)(?:\s*\||\s*\n)",
        transcript
    ):
        topic = match.group(1).strip()
        depth = match.group(2).strip().lower()
        slug = re.sub(r'[^a-zA-Z0-9-]', '-', topic.lower())[:50].strip('-')
        slug = re.sub(r'-+', '-', slug)
        # Avoid duplicating if same topic was already captured from /investigate-topic
        if not any(p['topic'] == topic for p in projects):
            projects.append({
                'slug': f"research-{today}-{slug}",
                'topic': topic,
                'framework': 'unknown',
                'depth': depth,
                'date': today,
            })

    return projects


def cleanup_stale_tmp():
    """Remove dedup files older than 24h."""
    import time
    cutoff = time.time() - 86400
    for f in glob.glob(os.path.join(tempfile.gettempdir(), "graph-update-*")):
        try:
            if os.path.getmtime(f) < cutoff:
                os.unlink(f)
        except OSError:
            pass


def main():
    cleanup_stale_tmp()

    data = json.load(sys.stdin)
    session_id = data.get("session_id", "unknown")

    # Record the source agent for provenance stamping on entities.
    agent = data.get("agent") or os.environ.get("AGAM_SOURCE_AGENT", "unknown")

    # Claude's Stop payload carries the reply; the watchdog's entry does not. Every
    # turn can use a recalled entity, so do this before the once-per-session exit.
    reply = data.get("last_assistant_message")
    if isinstance(reply, str) and isinstance(session_id, str):
        try:
            graph_receipts.mark_used(
                DB_PATH.with_name(graph_receipts.FILENAME), "claude", session_id, reply
            )
        except Exception:
            pass

    # Dedup: only run once per session. Sanitize session_id first so a hostile
    # or malformed id (slashes, ..) can't escape the temp dir.
    safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id))[:80] or "unknown"
    flag = os.path.join(tempfile.gettempdir(), f"graph-update-{safe_sid}")
    if os.path.exists(flag):
        sys.exit(0)

    # Resolve the transcript to scan. Cursor passes an explicit transcript_path
    # (and stores transcripts in a different tree), so honor it when present.
    # Claude's legacy path globs the sessions dir for the most recent file.
    transcript_path = data.get("transcript_path", "")
    if transcript_path and os.path.exists(transcript_path):
        target = transcript_path
    else:
        transcripts = sorted(
            glob.glob(str(SESSIONS_DIR / "**" / "*.jsonl"), recursive=True),
            key=os.path.getmtime,
        )
        if not transcripts:
            sys.exit(0)
        target = transcripts[-1]
        # The newest transcript may belong to another session. Claude names each
        # file after its session, so credit the one that was actually read.
        session_id = Path(target).stem

    # Read transcript (only last 50KB to stay fast)
    with open(target, errors="replace") as f:
        f.seek(max(0, os.path.getsize(target) - 50000))
        transcript = f.read()

    # Skip trivial sessions. Count Claude ("type":"user") and Cursor
    # ("role":"user") user turns. Whitespace-tolerant so both compact and
    # pretty-printed JSONL count correctly. The rest of the extraction below is
    # raw-text regex and works for either transcript shape.
    user_turns = len(re.findall(r'"(?:type|role)"\s*:\s*"user"', transcript))
    if user_turns < 3:
        sys.exit(0)

    # Claude's Stop payload names no agent. The installer sets AGAM_RECALL_AGENT
    # in Claude's own settings, so it identifies the client there.
    source_agent = agent
    if agent == "unknown" and os.environ.get("AGAM_RECALL_AGENT") == "claude":
        source_agent = "claude"
    source = known_source(source_agent, session_id)

    db = get_db()
    try:
        # One transaction covers the check and the facts, so a withdrawal cannot
        # land between them.
        db.execute("BEGIN IMMEDIATE")
        if is_withdrawn(db, source):
            sys.exit(0)

        def observe(name, kind, description=None):
            entity_id = observe_entity(db, normalize_name(name), kind, description, now(), source=source)
            if agent and agent != "unknown":
                set_prop(db, entity_id, "source-agent", agent)
            return entity_id

        projects = extract_projects_from_paths(transcript)
        today = datetime.now().strftime("%Y-%m-%d")
        user_entity = os.environ.get("AGAM_USER_ENTITY", "User").strip() or "User"
        for project in projects:
            entity_id = observe(project, "project")
            set_prop(db, entity_id, "last-worked", today)
            ensure_relation(db, user_entity, "works-on", entity_id)

        # Preserve the deterministic project choice for multi-project sessions.
        package_project = max(projects, default=None)
        for package in extract_npm_packages(transcript):
            entity_id = observe(package, "package", f"npm package {package}")
            if package_project:
                ensure_relation(db, normalize_name(package_project), "uses-package", entity_id)

        for research in extract_research_activity(transcript):
            entity_id = observe(research["slug"], "research-project", f"Research: {research['topic']}")
            for key in ("date", "framework", "depth"):
                if research.get(key) and research[key] != "unknown":
                    set_prop(db, entity_id, key, research[key])
            ensure_relation(db, user_entity, "researched", entity_id)

        if db.total_changes:
            db.commit()
            refresh_cache(db, NAMES_CACHE)

            # Rebuild concept index (keeps O(1) lookup in sync with graph)
            if KG_TOOL.exists():
                try:
                    subprocess.run(
                        [sys.executable, str(KG_TOOL), "build-index"],
                        capture_output=True, timeout=5
                    )
                except Exception:
                    pass

            # Check vault drift -- write stale marker if needed
            if VAULT_DIR.exists():
                graph_count = db.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
                vault_count = len(list(VAULT_DIR.glob("*.md")))
                drift = abs(graph_count - vault_count)
                if drift > 5 or (graph_count > 0 and drift / graph_count > 0.03):
                    VAULT_MARKER.parent.mkdir(parents=True, exist_ok=True)
                    with open(VAULT_MARKER, "w") as m:
                        m.write(f"drift={drift}\ngraph={graph_count}\nvault={vault_count}\n")
    finally:
        db.close()

    # Mark as done
    with open(flag, "w") as f:
        f.write(today)

    sys.exit(0)


if __name__ == "__main__":
    main()
