"""Find likely duplicates and unrestated facts. Reads only; the user decides."""

import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from . import graph_receipts
from .graph_sources import PRE_TRACKING, has_table

# An old lesson or decision can still be right, so age alone never lists one.
# Insights and corrections are the other two kinds of learning Agam records.
_AGELESS = {"lesson", "decision", "insight", "correction"}


def _duplicates(facts):
    """Group names that differ only in separators or word order, and equal descriptions."""
    groups = {}
    for fact in facts:
        words = re.findall(r"[^\W_]+", fact["name"].casefold())
        if words:
            groups.setdefault(("same letters", "".join(words)), []).append(fact)
            groups.setdefault(("same words", " ".join(sorted(words))), []).append(fact)
        text = " ".join(fact["description"].casefold().split())
        if text:
            groups.setdefault(("same type and description", fact["type"], text), []).append(fact)
    found = {}
    for key, members in groups.items():
        if len(members) > 1:
            found.setdefault(tuple(fact["name"] for fact in members), (key[0], members))
    return list(found.values())


def _day(value):
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def report(path, *, days, today=None):
    """Return {"duplicates": [(rule, facts)], "unrestated": [fact]} for current facts."""
    with closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows = db.execute(
            """SELECT id,name,type,description,updated FROM entities e
               WHERE NOT EXISTS (SELECT 1 FROM properties p WHERE p.entity_id=e.id
                                 AND p.key='status' AND p.value='obsolete')
               ORDER BY name"""
        ).fetchall()
        sources = {}
        if has_table(db, "fact_sources"):
            for entity_id, agent, session, withdrawn in db.execute(
                """SELECT entity_id,agent,session_id,withdrawn_at IS NOT NULL
                   FROM fact_sources ORDER BY recorded_at DESC"""
            ):
                sources.setdefault(entity_id, []).append((agent, session, bool(withdrawn)))
    try:
        _, recalled = graph_receipts.counts(Path(path).with_name(graph_receipts.FILENAME))
    except sqlite3.Error:
        recalled = {}
    facts = [
        {"name": name, "type": kind, "description": description or "", "updated": _day(updated),
         "sources": sources.get(entity_id, [(PRE_TRACKING, "", False)]),
         "recalled": recalled.get(name, (0, 0))[0]}
        for entity_id, name, kind, description, updated in rows
    ]
    cutoff = (today or date.today()) - timedelta(days=days)
    return {
        "duplicates": _duplicates(facts),
        "unrestated": sorted(
            (fact for fact in facts if fact["type"].lower() not in _AGELESS
             and fact["updated"] and fact["updated"] < cutoff),
            key=lambda fact: (fact["updated"], fact["name"]),
        ),
    }


def describe(fact):
    """One line with the fact's sources and counts."""
    parts = []
    sessions = [f"{agent}:{session}" for agent, session, withdrawn in fact["sources"]
                if agent != PRE_TRACKING and not withdrawn]
    if sessions:
        more = f" and {len(sessions) - 3} more" if len(sessions) > 3 else ""
        parts.append(f"{len(sessions)} session(s) {', '.join(sessions[:3])}{more}")
    if any(agent == PRE_TRACKING for agent, _, _ in fact["sources"]):
        parts.append("a source with no session")
    withdrawn = sum(row[2] for row in fact["sources"])
    if withdrawn:
        parts.append(f"{withdrawn} withdrawn")
    return (f"{fact['name']} [{fact['type']}] last stated {fact['updated'] or 'unknown'}; "
            f"from {'; '.join(parts)}; recalled in {fact['recalled']} session(s)")
