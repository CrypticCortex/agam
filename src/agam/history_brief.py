"""Build a read-only brief or collect an explicit handoff's local edit list."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from . import activity, code_evidence, conversations, history_view, preferences, work_memory
from .continuity import _possible_answers, _project


def recent_edits(root, *, agent, cwd, session):
    """Promote only the writer's own unexpired edit paths, with no guess across checkouts."""
    policy = conversations.load_policy(root)
    source = conversations._source(policy, agent, cwd) if policy else None
    profile = activity._reader(policy, agent) if source else None
    if not profile or source not in policy["profiles"][profile]["sources"] or not session:
        return []
    try:
        with closing(conversations._connect(activity._store(root, profile))) as db:
            db.execute("BEGIN")
            if conversations._meta(db, "policy") != conversations._digest(policy):
                return []
            now = activity._now()
            rows = db.execute(
                """SELECT path FROM traces WHERE source_id=? AND source_agent=? AND session_id=?
                   AND recorded_at BETWEEN ? AND ? GROUP BY path ORDER BY MAX(seq) DESC LIMIT 5""",
                (source, agent, session, (now-activity.TTL).isoformat(), now.isoformat()),
            )
            base = Path(policy["sources"][source]["root"])
            files = [str((base / row[0]).relative_to(cwd)) for row in rows]
        return files if len(files) <= 4 and conversations.load_policy(root) == policy else []
    except (OSError, ValueError, sqlite3.Error):
        return []


def resume(root, *, agent, cwd, session="", work=""):
    """Keep separate items separate. Only one selected item can produce a plan."""
    policy = conversations.load_policy(root)
    unavailable = {"status": "unavailable"}
    try:
        with history_view.reader(root, agent, policy) as view:
            source, _ = _project(policy, agent, conversations.canonical_cwd(root, policy, cwd), "")
            if not source:
                return unavailable
            if not work:
                keys = [r["work"] for r in view.search(project=source, kind="handoff", limit=12)]
                if not keys:
                    return {"status": "empty"}
                if len(keys) > 1:
                    return {"status": "choose_work", "items": keys}
                work = keys[0]
            selector = dict(project=source, work=work.casefold())
            hands = view.search(**selector, kind="handoff", limit=1)
            decisions = view.search(**selector, kind="decision", limit=6)
            failures = view.search(**selector, kind="failure", limit=4)
            if not (hands or decisions or failures):
                return {"status": "empty"}
            answers = _possible_answers(view, hands, dict(selector, exclude_session=session))
        checked = 0

        def describe(row):
            nonlocal checked
            parsed = work_memory.parse(row["text"], explicit=work_memory.explicit_note(row))
            item = {key: row[key] for key in ("event_id", "source_agent", "session_id", "work", "via_alias")
                    if key in row}
            if parsed:
                item.update({key.lower().replace(" ", "_"): value for key, value in parsed[2].items()
                             if key != "Evidence"})
                if "Evidence" in parsed[2]:
                    item["verification"] = {"state": "unknown"}
                    if checked < 3:
                        checked += 1
                        result = code_evidence.assess(root, agent=agent, cwd=cwd, record=row)
                        if result:
                            item["verification"] = result
            elif len(row["text"].encode()) <= 2048:
                item["text"] = row["text"]
            else:
                item["note"] = "text omitted"
            return item

        brief = dict(status="ready", source_id=source, work=work.casefold(), quoted_evidence=True,
                     handoff=describe(hands[0]) if hands else None,
                     decisions=[describe(row) for row in decisions],
                     failures=[describe(row) for row in failures],
                     possible_answers=[describe(row) for row in answers],
                     preferences=preferences.effective(root, policy=policy, agent=agent, cwd=cwd,
                                                       session=session, project=source))
        return brief if conversations.load_policy(root) == policy else unavailable
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return unavailable
