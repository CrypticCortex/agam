"""Derive proposals from one authorized snapshot. Only confirmation writes a note."""

from __future__ import annotations

import re
import sqlite3

from . import conversations as store, failures, history_view, work_memory
from .continuity import _project


_WINDOW = 50
_REVIEW = re.compile(r"\[Agam review ([0-9a-f]{64}) ")
_LABELS = (
    ("correction", re.compile(r"(?:correction:|actually,|no,)\s+(.+)", re.I)),
    ("constraint", re.compile(r"(?:constraint:|requirement:)\s+(.+)", re.I)),
    ("constraint", re.compile(r"((?:please )?(?:never|always|do not|don't|must|only use)\s+.+)", re.I)),
    ("decision", re.compile(r"(?:decision:|(?:we|i) decided to|we agreed to)\s+(.+)", re.I)),
    ("handoff", re.compile(r"(?:next(?: step)?|todo|to do|pending|handoff):\s+(.+)", re.I)),
)
_FIX = re.compile(r"(?:fix:|fixed by|resolution:)\s+(.+)", re.I)


def _proposal(row, kind, text, reason, *, work="", prior=()):
    """Do not clip negations, join unrelated tickets, or introduce extra note fields."""
    keys = {key.casefold() for key in history_view._TICKET.findall(text)}
    if work:
        keys.add(work.casefold())
    if len(keys) > 1 or not text.isprintable() or len(text.encode()) > 640 or text.endswith("?"):
        return None
    # A dangling flag such as --token could otherwise consume the provenance on capture.
    if "[Agam review" in text or store.redact(text + " [Agam") != text + " [Agam":
        return None
    work = next(iter(keys), "")
    if work and not work_memory.WORK.fullmatch(work):
        return None
    evidence = [event["event_id"] for event in (*prior, row)]
    candidate_id = store._digest([kind, work, text, evidence])
    return dict(candidate_id=candidate_id, kind=kind, work=work, text=text, reason=reason, evidence=evidence,
                source_id=row["source_id"], source_agent=row["source_agent"], session_id=row["session_id"],
                role=row["role"], recorded_at=row["recorded_at"])


def _claim(row):
    # Whole turns only. Never mine a pasted log, quoted block or part of a longer argument.
    text = row["text"]
    if len(text) > 768 or row.get("kind") or work_memory.reserved_turn(row["turn_id"]):
        return None
    body = text.strip()
    work = ""
    if body.startswith("Work item: "):
        key, _, body = body.partition("\n")
        work = key[len("Work item: "):].strip()
        if not work_memory.WORK.fullmatch(work):
            return None
    if not body.isprintable():
        return None
    for kind, pattern in _LABELS:
        if kind in ("correction", "constraint") and row["role"] != "user":
            continue
        if match := pattern.fullmatch(body):
            reason = f"Explicit {kind} from the {row['role']}. Review the quoted claim before reuse."
            return _proposal(row, kind, match[1].strip(), reason, work=work)
    return None


def _resolution(view, row):
    # A live resolution is not permission to quote a withdrawn failure.
    resolution = work_memory.parse(row["text"], explicit=True)
    if not resolution:
        return None
    fields = resolution[2]
    history = view.timeline(row["source_id"], row["work"], before=row["seq"], limit=_WINDOW)
    failed = next((r for r in history if r["event_id"] == fields["Resolves"] and r["kind"] == "failure"), None)
    if not failed:
        return None
    parsed = work_memory.parse(failed["text"], explicit=True)
    if not parsed or "Evidence" in parsed[2]:
        return None  # Do not strip file-specific access checks by copying an anchored note.
    attempt = parsed[2]
    text = (f"{attempt['Tried']} failed because {attempt['Failed because']}. "
            f"Reported resolution: {fields['Reason']}")
    return _proposal(row, "lesson", text, "Explicit resolution for this work item. Verify applicability.",
                     work=row["work"], prior=(failed,))


def _same_session(left, right):
    return left["source_agent"] == right["source_agent"] and left["session_id"] == right["session_id"]


def _topic(item):
    return "review-" + item["candidate_id"][:48]


def _retry(success, failed, turns):
    link = failures.SUCCESS.fullmatch(success["text"])
    first = failed.get(link[1]) if link else None
    if not first or first["seq"] >= success["seq"] or not _same_session(first, success):
        return None
    attempt = failures.FAILURE.fullmatch(first["text"])
    if not attempt:
        return None
    words = failures.command_words(attempt[1])
    for other in failed.values():
        if other["seq"] > success["seq"] and _same_session(other, success):
            match = failures.FAILURE.fullmatch(other["text"])
            if match and failures.command_words(match[1]) == words:
                return None  # The command has already failed again.
    prior = [first]
    text = f"{attempt[1]} returned exit {attempt[2]}, then a matching retry returned exit 0."
    between = [r for r in turns if first["seq"] < r["seq"] < success["seq"] and _same_session(r, success)]
    if len(between) == 1 and (fix := _FIX.fullmatch(between[0]["text"].strip())):
        text += " Reported fix: " + fix[1]
        prior.append(between[0])
    return _proposal(success, "lesson", text,
                     "Same session and command after wrapper removal. Exit codes alone do not establish cause.",
                     prior=prior)


def _review(root, agent, cwd, work):
    policy = store.load_policy(root)
    with history_view.reader(root, agent, policy) as view:
        project, _ = _project(policy, agent, store.canonical_cwd(root, policy, cwd), "")
        if not view.complete or not project or work and not work_memory.WORK.fullmatch(work):
            return [], None
        snapshot = (store._digest(policy), project, int(store._meta(view.db, "published_through")))
        turns = view.search(project=project, limit=_WINDOW)
        failed = {r["event_id"]: r for r in view.search(project=project, observed=True, limit=_WINDOW)}
        successes = view.search(project=project, observed="success", limit=_WINDOW) if failed else []
        # Any later approval must also be inside our ordinary turn window.
        floor = turns[-1]["seq"] if len(turns) == _WINDOW else 0
        reviewed = {m[1] for row in turns if work_memory.explicit_note(row) and (m := _REVIEW.search(row["text"]))}
        items, seen = [], set()
        for row in sorted((*turns, *successes), key=lambda r: -r["seq"]):
            if row["seq"] < floor:
                break
            if row.get("kind") == "resolution":
                item = _resolution(view, row)
            elif row["turn_id"].startswith(work_memory.OBSERVED):
                item = _retry(row, failed, turns)
            else:
                item = _claim(row)
            if not item or work and item["work"] and item["work"] != work.casefold():
                continue
            key = (item["kind"], item["work"], item["text"])
            if key in seen:
                continue
            seen.add(key)
            if item["candidate_id"] in reviewed:
                continue
            destination = item["work"] or work.casefold()
            if item["kind"] == "handoff" and destination:
                if view.search(project=project, work=destination, kind="handoff", limit=1):
                    continue  # Do not replace an active handoff with a suggestion.
            elif destination:
                slot = work_memory.slot(destination, "decision", {"Topic": _topic(item)})
                if view.db.execute("SELECT 1 FROM work_notes WHERE source_id=? AND slot=? AND current=1",
                                   (project, slot)).fetchone():
                    continue
            items.append(item)
        return items, snapshot


def suggest(root, *, agent, cwd, work="", limit=12):
    """Read-only, even when a policy or source is unavailable."""
    try:
        items, _ = _review(root, agent, cwd, work)
        return items[:max(0, min(int(limit), _WINDOW))]
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []


def promote(root, *, agent, cwd, session_id, candidate_id, work="", confirm=False):
    """Recompute the approved content. No caller-provided prose reaches the note."""
    if confirm is not True:
        return {"status": "needs_confirmation"}
    if not isinstance(candidate_id, str) or not work_memory.EVENT_ID.fullmatch(candidate_id):
        return {"status": "invalid"}
    try:
        items, snapshot = _review(root, agent, cwd, work)
        item = next((item for item in items if item["candidate_id"] == candidate_id), None)
        if not item:
            return {"status": "unavailable"}
        destination = item["work"] or work
        if not destination:
            return {"status": "invalid", "reason": "work_required"}
        source = f"[Agam review {candidate_id} {item['source_agent']} {item['role']} {' '.join(item['evidence'])}]"
        if item["kind"] == "handoff":
            values = {"State": "Reviewed pending task " + source, "Next": item["text"]}
            text = work_memory.format_note("handoff", destination, values)
        else:
            values = {"Decision": f"{item['kind'].capitalize()}: {item['text']} {source}", "Topic": _topic(item)}
            text = work_memory.format_note("decision", destination, values)
        return store.capture(root, agent=agent, session_id=session_id, cwd=cwd, turn_id="note",
                             role="assistant", text=text, note=True, _expected_snapshot=snapshot)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {"status": "unavailable"}
