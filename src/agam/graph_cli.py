"""Knowledge graph lifecycle, maintenance and digest commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .cli_common import _format_size, _home, _operator_allowed


def _kg_path() -> Path:
    """Default KG path; overridable via AGAM_KG_PATH for tests."""
    from .paths import kg_path

    neutral = kg_path()
    if os.environ.get("AGAM_KG_PATH") or os.environ.get("AGAM_DATA_HOME"):
        return neutral
    legacy = _home() / ".claude" / "knowledge" / "graph.db"
    # Prefer the agent-neutral graph. Fall back only for pre-migration installs
    # so maintenance commands remain safe during an upgrade.
    return neutral if neutral.exists() or not legacy.exists() else legacy


_REPORT_USAGE = """\
Evidence and reports:
    kg retract --agent <a> --session <id>         Withdraw a session and close facts only it supports
    kg impact --agent <a> --session <id>          Check published copies and Markdown after withdrawal
    kg dependencies NAME [--depth N] [--limit N]  Trace change impact through current graph evidence
    kg receipts                                   Count recalled entities and those replies named
    kg consolidate [--days N] [--limit N]         Report likely duplicates and unrestated facts
"""


def withdraw_session(agent: str, session_id: str) -> dict:
    """Withdraw one session from the graph. Safe to repeat; never raises for graph faults.

    ``status`` is ``withdrawn``, ``missing`` (no graph, so nothing was recorded),
    ``invalid`` (the IDs name no single session) or ``failed``. ``closed`` lists
    the entities this call closed.
    """
    import sqlite3

    from .tools.graph_sources import withdraw

    if not _operator_allowed():
        return {"status": "failed", "closed": [], "reason": "operator_required"}
    try:
        kg = _kg_path()
        if not kg.exists():
            return {"status": "missing", "closed": []}
        result = withdraw(kg, agent, session_id)
        if result["status"] == "withdrawn":
            result["impact"] = _impact(kg, agent, session_id)
        return result
    except (OSError, sqlite3.Error) as error:
        return {"status": "failed", "closed": [], "reason": str(error)}


def _impact(kg: Path, agent: str, session_id: str) -> dict:
    import sqlite3

    from .impact import report

    try:
        return report(kg, agent, session_id)
    except (OSError, ValueError, sqlite3.Error):
        return {"status": "unavailable"}


def _cmd_impact(args: argparse.Namespace) -> int:
    result = _impact(_kg_path(), args.agent, args.session)
    print(json.dumps(result, indent=2))
    return int(result["status"] != "ok")


def _cmd_dependencies(args: argparse.Namespace) -> int:
    from .graph_impact import dependencies

    result = dependencies(_kg_path(), args.name, depth=args.depth, limit=args.limit, direction=args.direction)
    print(json.dumps(result, indent=2))
    return int(result["status"] != "ok")


def _cmd_retract(args: argparse.Namespace) -> int:
    result = withdraw_session(args.agent, args.session)
    if result["status"] != "withdrawn":
        reason = {
            "missing": f"no KG at {_kg_path()}.",
            "invalid": "that session ID does not identify one session.",
        }.get(result["status"], result.get("reason", ""))
        print(f"[agam kg retract] {reason}", file=sys.stderr)
        return 1
    print(f"[agam kg retract] {args.agent} session {args.session} is withdrawn.")
    print(f"Closed {len(result['closed'])} fact(s) that no other source supports; "
          f"kept {result['kept']} that another source supports.")
    for name in result["closed"]:
        print(f"  x {name}")
    if result["markdown"]:
        print("These Markdown entries came from this session. They were not changed:")
        for entry in result["markdown"]:
            print(f"  {entry['file']}: {entry['title']}")
        print("SUVADU.md may also keep an audit line for each.")
    impact = result["impact"]
    if impact["status"] == "ok":
        print("Publication:", impact["publication"], impact["version"] or "")
        for item in impact["facts"]:
            print(f"  {item['name']}: {item['effect']}, published copy {item['publication']}")
        if impact["relationships_for_review"]:
            print(f"Relationships to review: {len(impact['relationships_for_review'])}")
    else:
        print("Publication impact unknown.")
    print("Review again with agam kg impact --agent AGENT --session ID.")
    print("Published Codex stores keep these facts until you publish them again.")
    return 0


def _cmd_receipts(_args: argparse.Namespace) -> int:
    from .tools import graph_receipts

    agents, entities = graph_receipts.counts(_kg_path().with_name(graph_receipts.FILENAME))
    print(f"{'agent':<8} {'sessions':>8} {'shown':>6}  used")
    for agent in ("claude", "codex", "cursor"):
        if agent == "cursor":
            # Cursor reads a rendered rule file, not the recall hook.
            sessions = shown = "-"
        else:
            sessions, shown, used = agents.get(agent, (0, 0, 0))
        print(f"{agent:<8} {sessions:>8} {shown:>6}  {used if agent == 'claude' else 'not measured'}")
    if entities:
        print("Most shown (used counts Claude only):")
        for name, (shown, used) in list(entities.items())[:10]:
            print(f"  {name}: shown {shown}, used {used}")
    return 0


def _cmd_consolidate(args: argparse.Namespace) -> int:
    import sqlite3

    from .tools.graph_consolidation import describe, report

    kg = _kg_path()
    if not kg.exists():
        print(f"[agam kg consolidate] no KG at {kg}.", file=sys.stderr)
        return 1
    try:
        found = report(kg, days=args.days)
    except sqlite3.Error as error:
        print(f"[agam kg consolidate] {error}", file=sys.stderr)
        return 1
    duplicates, unrestated = found["duplicates"], found["unrestated"]
    print(f"Likely duplicates: {len(duplicates)}")
    for rule, facts in duplicates[:args.limit]:
        print(f"  {rule}:")
        for fact in facts:
            print(f"    {describe(fact)}")
    print(f"Not stated again for {args.days} days: {len(unrestated)}")
    for fact in unrestated[:args.limit]:
        print(f"  {describe(fact)}")
    if max(len(duplicates), len(unrestated)) > args.limit:
        print(f"Showing the first {args.limit} of each. Use --limit to see more.")
    print("Nothing was changed. Close an item with `agam supersede` or `agam obsolete`.")
    return 0


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise ValueError
    return number


def _report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agam kg")
    commands = parser.add_subparsers(dest="command", required=True)
    retract = commands.add_parser("retract", help="Withdraw a session from the graph.")
    retract.add_argument("--agent", required=True, choices=("claude", "codex", "cursor"))
    retract.add_argument("--session", required=True)
    retract.set_defaults(run=_cmd_retract)
    impact = commands.add_parser("impact", help="Check a withdrawn session against the active publication.")
    impact.add_argument("--agent", required=True, choices=("claude", "codex", "cursor"))
    impact.add_argument("--session", required=True)
    impact.set_defaults(run=_cmd_impact)
    dependencies = commands.add_parser(
        "dependencies", help="Trace current relationships and quote change evidence as JSON."
    )
    dependencies.add_argument("name", metavar="NAME")
    dependencies.add_argument("--direction", choices=("both", "incoming", "outgoing"), default="both")
    dependencies.add_argument("--depth", type=int, choices=range(1, 4), default=2, help="Hops (default 2).")
    dependencies.add_argument("--limit", type=int, choices=range(1, 51), default=20,
                              metavar="N", help="1 to 50 results (default 20).")
    dependencies.set_defaults(run=_cmd_dependencies)
    receipts = commands.add_parser("receipts", help="Count recalled entities.")
    receipts.set_defaults(run=_cmd_receipts)
    consolidate = commands.add_parser("consolidate", help="Report facts to review.")
    consolidate.add_argument("--days", type=_positive, default=180)
    consolidate.add_argument("--limit", type=_positive, default=20)
    consolidate.set_defaults(run=_cmd_consolidate)
    return parser


def graph_command(args: list[str]) -> int:
    """Run the installed standalone graph tool with the operator's selected DB."""
    import subprocess

    if not _operator_allowed():
        return 1
    if not args or args[0] in ("-h", "--help"):
        from .tools.knowledge_graph import __doc__ as usage
        print(usage + _REPORT_USAGE)
        return 0
    if args[0] in ("retract", "impact", "dependencies", "receipts", "consolidate"):
        try:
            options = _report_parser().parse_args(args)
        except SystemExit as stop:
            return int(stop.code or 0)
        return options.run(options)
    return subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name("tools") / "knowledge_graph.py"), *args],
        env={**os.environ, "AGAM_KG_PATH": str(_kg_path())},
    ).returncode


def backfill_source_agent(kg_path: Path, agent: str) -> int:
    """Stamp source-agent=<agent> on every entity that lacks the property.

    Used to attribute the pre-existing graph (built before provenance existed)
    to the incumbent agent, and idempotent thereafter -- already-tagged entities
    (e.g. source-agent=cursor) are left alone. Returns the count tagged.
    """
    import sqlite3
    from datetime import datetime, timezone

    if not kg_path.exists():
        return 0
    ts = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(kg_path), timeout=10)
    try:
        cur = conn.execute(
            """INSERT INTO properties (entity_id, key, value, updated)
               SELECT e.id, 'source-agent', ?, ?
               FROM entities e
               WHERE NOT EXISTS (
                   SELECT 1 FROM properties p
                   WHERE p.entity_id = e.id AND p.key = 'source-agent'
               )""",
            (agent, ts),
        )
        conn.commit()
        return cur.rowcount if cur.rowcount is not None else 0
    except sqlite3.OperationalError:
        # Graph predates the expected schema (no entities/properties table).
        # Nothing to backfill; don't fail the install.
        return 0
    finally:
        conn.close()


def _cmd_tag_source(args: argparse.Namespace) -> int:
    """Backfill source-agent provenance on untagged entities."""
    if not _operator_allowed():
        return 1
    kg = _kg_path()
    if not kg.exists():
        print(f"[agam tag-source] no KG at {kg}.", file=sys.stderr)
        return 1
    n = backfill_source_agent(kg, args.agent)
    print(f"[agam tag-source] tagged {n} untagged entit{'y' if n == 1 else 'ies'} as source-agent={args.agent}.")
    return 0


def _cmd_obsolete(args: argparse.Namespace) -> int:
    """Mark an entity as obsolete so graph_recall stops surfacing it.

    The entity stays in the database (forensic value) but carries
    ``status=obsolete`` + ``obsoleted-at=<iso>`` + optional ``obsolete-reason``.
    Set ``AGAM_INCLUDE_OBSOLETE=1`` for graph_recall to surface it again.

    Idempotent: re-marking the same entity refreshes the timestamp and reason.
    """
    import sqlite3
    from datetime import datetime, timezone
    from agam.tools.knowledge_graph import normalize_name

    if not _operator_allowed():
        return 1
    kg = _kg_path()
    if not kg.exists():
        print(f"[agam obsolete] no KG at {kg}. Run `agam init` first.", file=sys.stderr)
        return 1

    if hasattr(args, "replacement") and not normalize_name(args.replacement.strip()):
        print("Choose a non-empty replacement entity.", file=sys.stderr)
        return 1

    # Entities are written through normalize_name() (PascalCase / camelCase /
    # snake_case -> kebab-case). The user can pass any form -- "VoiceFNOL",
    # "voice_fnol", "voice-fnol" -- so normalize before the lookup. Without
    # this, ``agam obsolete VoiceFNOL`` looks up "voicefnol" and finds nothing.
    normalized = normalize_name(args.entity)

    conn = sqlite3.connect(str(kg), timeout=5)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, name FROM entities WHERE name = ? LIMIT 1",
            (normalized,),
        ).fetchone()
        if not row:
            print(
                f"[agam obsolete] no entity named {args.entity!r} "
                f"(normalized: {normalized!r}).",
                file=sys.stderr,
            )
            return 1
        eid, canonical_name = row[0], row[1]

        ts = datetime.now(timezone.utc).isoformat()
        updates = [(eid, "status", "obsolete"), (eid, "obsoleted-at", ts)]
        if args.reason:
            from .conversations import redact
            updates.append((eid, "obsolete-reason", redact(args.reason)))
        if getattr(args, "replacement", None):
            replacement = conn.execute(
                """SELECT e.id, e.name FROM entities e WHERE e.name = ?
                   AND NOT EXISTS (SELECT 1 FROM properties p WHERE p.entity_id=e.id
                                   AND p.key='status' AND p.value='obsolete')""",
                (normalize_name(args.replacement),),
            ).fetchone()
            if not replacement or replacement[0] == eid:
                print("Choose a different, active replacement entity.", file=sys.stderr)
                return 1
            previous = conn.execute(
                "SELECT value FROM properties WHERE entity_id=? AND key='superseded-by'", (eid,)
            ).fetchone()
            if previous:
                if previous[0] == replacement[1]:
                    print(f"{canonical_name} was already superseded by {replacement[1]}.")
                    return 0
                print("This entity already has a successor.", file=sys.stderr)
                return 1
            updates.extend([(eid, "superseded-at", ts), (eid, "superseded-by", replacement[1])])
            conn.execute(
                """INSERT INTO properties (entity_id, key, value, updated)
                   VALUES (?, 'valid-from', ?, ?) ON CONFLICT(entity_id, key) DO NOTHING""",
                (replacement[0], ts, ts),
            )
        for entity_id, key, value in updates:
            conn.execute(
                "INSERT INTO properties (entity_id, key, value, updated) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(entity_id, key) DO UPDATE SET "
                "value=excluded.value, updated=excluded.updated",
                (entity_id, key, value, ts),
            )
        conn.commit()
    finally:
        conn.close()

    if getattr(args, "replacement", None):
        print(f"[agam supersede] {canonical_name} superseded by {replacement[1]}.")
    else:
        print(f"[agam obsolete] {canonical_name} marked obsolete.")
    if args.reason:
        print(f"[agam obsolete] reason: {redact(args.reason)}")
    print(
        "[agam obsolete] graph_recall will skip this entity. "
        "Set AGAM_INCLUDE_OBSOLETE=1 to surface it for forensic queries."
    )
    return 0


# ---------------------------------------------------------------------------
# repair -- SQLite integrity check + vacuum + reindex
# ---------------------------------------------------------------------------


def _cmd_repair(args: argparse.Namespace) -> int:
    """Check + repair the knowledge graph SQLite database.

    Three operations:
      1. ``PRAGMA integrity_check`` -- detects corruption.
      2. ``VACUUM`` -- reclaims unused space, rebuilds the file compactly.
      3. ``REINDEX`` -- rebuilds all indexes including FTS5 tokens.

    ``--dry-run`` runs only the integrity check.
    """
    import sqlite3

    if not _operator_allowed():
        return 1
    kg = _kg_path()
    if not kg.exists():
        print(f"[agam repair] no KG at {kg}. Nothing to repair.", file=sys.stderr)
        return 1

    size_before = kg.stat().st_size

    conn = sqlite3.connect(str(kg), timeout=10)
    try:
        # Step 1: integrity check. ``ok`` is the only passing value.
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        result = [r[0] for r in rows] if rows else []
        ok = len(result) == 1 and result[0] == "ok"
        if ok:
            print("[agam repair] integrity_check: OK")
        else:
            print("[agam repair] integrity_check FAILED:")
            for line in result:
                print(f"  {line}")
            print(
                "[agam repair] corruption detected. Restore from backup or "
                "rebuild via `agam bootstrap`. VACUUM may make things worse "
                "on a corrupt file, skipping.",
                file=sys.stderr,
            )
            return 1

        if args.dry_run:
            print("[agam repair] dry-run, skipping VACUUM + REINDEX.")
            return 0

        # Step 2: vacuum. Releases space; rebuilds the file. Cannot run
        # inside a transaction, so close cleanly between ops.
        conn.execute("VACUUM")
        # Step 3: reindex.
        conn.execute("REINDEX")
        conn.commit()
    finally:
        conn.close()

    size_after = kg.stat().st_size
    reclaimed = size_before - size_after
    print(
        f"[agam repair] vacuum + reindex done. "
        f"size: {_format_size(size_before)} -> {_format_size(size_after)} "
        f"(reclaimed {_format_size(max(reclaimed, 0))})"
    )
    return 0


# ---------------------------------------------------------------------------
# digest -- daily summary of what Agam has been doing
# ---------------------------------------------------------------------------


def _cmd_digest(args: argparse.Namespace) -> int:
    """Print a summary of Agam activity in the last ``--since`` days (default 1).

    Shows: new entities created, entities marked obsolete, work-log lines
    added, watchdog sessions processed, doctor health snapshot. Useful as a
    daily "what did Agam do for me" rollup.
    """
    import sqlite3
    from datetime import datetime, timedelta, timezone

    since_days = max(int(args.since), 0)
    cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
    cutoff_iso = cutoff.isoformat()
    cutoff_naive = cutoff.replace(tzinfo=None).isoformat()

    from agam import paths as agam_paths

    if not _operator_allowed():
        return 1
    kg = _kg_path()
    print(f"Agam digest (last {since_days} day{'s' if since_days != 1 else ''})")
    print("=" * 60)

    # ----- KG growth -----------------------------------------------------
    if kg.exists():
        try:
            conn = sqlite3.connect(str(kg), timeout=5)
            new_ents = conn.execute(
                "SELECT name, type FROM entities WHERE created >= ? OR created >= ? "
                "ORDER BY created DESC LIMIT 20",
                (cutoff_iso, cutoff_naive),
            ).fetchall()
            obs_ents = conn.execute(
                """SELECT e.name, p.value FROM entities e
                   JOIN properties p ON p.entity_id = e.id
                   WHERE p.key = 'obsoleted-at' AND p.value >= ?
                   ORDER BY p.value DESC LIMIT 20""",
                (cutoff_iso,),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            conn.close()

            print(f"\nKnowledge graph: {total} entities total")
            if new_ents:
                print(f"  New ({len(new_ents)}):")
                for name, etype in new_ents[:10]:
                    print(f"    + {name} ({etype})")
                if len(new_ents) > 10:
                    print(f"    ... and {len(new_ents) - 10} more")
            else:
                print("  No new entities.")
            if obs_ents:
                print(f"  Obsoleted ({len(obs_ents)}):")
                for name, ts in obs_ents[:10]:
                    print(f"    x {name} (at {ts[:10]})")
        except Exception as exc:  # noqa: BLE001
            print(f"\nKnowledge graph: error reading -- {exc}")
    else:
        print("\nKnowledge graph: not present (run `agam init`)")

    # ----- AGAM.md learnings ---------------------------------------------
    agam_md = agam_paths.identity_dir() / "AGAM.md"
    if agam_md.exists():
        try:
            text = agam_md.read_text(encoding="utf-8")
            # Heuristic: count [lesson] / [insight] / [correction] markers
            # in the file. Doesn't track when each was added but does give a
            # current snapshot count.
            n_lesson = text.count("[lesson]")
            n_insight = text.count("[insight]")
            n_correction = text.count("[correction]")
            print(
                f"\nLearnings (cumulative): "
                f"{n_lesson} lessons, {n_insight} insights, {n_correction} corrections"
            )
        except OSError:
            pass

    # ----- watchdog activity ---------------------------------------------
    processed = agam_paths.identity_dir() / ".processed-sessions.jsonl"
    if processed.exists():
        try:
            n_total = 0
            n_recent = 0
            cutoff_ts = cutoff.timestamp()
            for line in processed.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                n_total += 1
                # Each line has a ts field; cheap text-scan for the threshold
                if '"ts":' in line:
                    import re as _re
                    m = _re.search(r'"ts":\s*([\d.]+)', line)
                    if m and float(m.group(1)) >= cutoff_ts:
                        n_recent += 1
            print(
                f"\nWatchdog: {n_recent} sessions processed in window "
                f"({n_total} total all-time)"
            )
        except OSError:
            pass

    print("")
    return 0
