"""History operations with explicit reader and writer boundaries."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import conversations, history_view, preferences, recall_receipts, work_memory
from .cli_common import _operator_allowed
from .continuity import HOOK_HISTORY_BYTES, context_for


# Statuses of graph_cli.withdraw_session that leave nothing to repeat.
_GRAPH_DONE = frozenset({"withdrawn", "ok", "missing"})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agam history")
    parser.add_argument("action", choices=("search", "context", "status", "import", "publish", "wire",
                                              "handoff", "decision", "failure", "failures", "alias", "retract",
                                              "metrics", "feedback", "outcome", "alternatives", "resolve", "check", "timeline", "suggest", "promote",
                                              "prefer", "preferences", "dashboard", "resume"))
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--agent", choices=sorted(conversations.AGENTS), required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--session", default="")
    parser.add_argument("--file", type=Path)
    parser.add_argument("--transcript-root", type=Path)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--event-id", default="")
    parser.add_argument("--work", default="", help="Work item key, for example PR-123.")
    parser.add_argument("--topic", help="Decision subject within --work, such as storage or testing.")
    parser.add_argument("--based-on", default="", help="Event ID this note revises. A stale update goes to alternatives.")
    parser.add_argument("--objective", help="Goal for this handoff.")
    parser.add_argument("--recent-edits", action="store_true", help="Anchor this handoff to this session's recent edits.")
    parser.add_argument("--path", action="append", help="Tracked file relative to cwd. Repeat for handoffs.")
    parser.add_argument("--selector", help="Claim to verify, e.g. json:/scripts/test or python:Class.method.")
    parser.add_argument("--expected", help="Expected scalar or Python present/absent. Defaults to the observed value.")
    parser.add_argument("--test-result", choices=("passed", "failed"), help="Reported test result for this snapshot.")
    parser.add_argument("--before", type=int, default=0, help="Timeline entries before this sequence number.")
    parser.add_argument("--scope", choices=preferences.SCOPES, help="Where a preference should apply.")
    parser.add_argument("--key", help="Preference name, e.g. reply-style.")
    parser.add_argument("--task", help="Shared identifier for an isolated pair of task runs.")
    parser.add_argument("--condition", choices=("memory", "baseline"))
    parser.add_argument("--elapsed-ms", type=int)
    parser.add_argument("--tokens", type=int)
    parser.add_argument("--avoided-repeats", type=int, default=0)
    parser.add_argument("--avoided-retries", type=int, default=0)
    parser.add_argument("--handoff", action="store_true", help="Report a successful handoff for this task run.")
    parser.add_argument("--candidate-id", help="Suggestion to confirm.")
    parser.add_argument("--confirm", action="store_true", help="Confirm promotion of a reviewed candidate.")
    parser.add_argument("--explain", action="store_true", help="Preview hook selection and omissions without receipts.")
    parser.add_argument("--around", type=int, choices=range(1, 11), help="Show nearby events in the same writer session.")
    parser.add_argument("--match", choices=("any", "all"), default="any", help="Full-text search term matching.")
    parser.add_argument("--state", help="Current handoff state.")
    parser.add_argument("--next", dest="next_step", help="Next handoff step.")
    parser.add_argument("--open", dest="open_loops", help="Unresolved handoff questions.")
    parser.add_argument("--reason", help="Reason for a failure, resolution or rating.")
    parser.add_argument("--command", help="Command of a failed approach; a command that starts with it gets this note.")
    parser.add_argument("--entity", help="Graph entity of a failed approach; a prompt that names it gets this note.")
    parser.add_argument("--to", help="Work item that continues --work.")
    parser.add_argument("--remove", action="store_true", help="Remove an alias or a scoped preference.")
    parser.add_argument("--rebuild", action="store_true",
                        help="With publish: recreate the authorized views after a policy change or upgrade.")
    parser.add_argument("--turn", default="", help="Stable turn ID for a measured context packet.")
    options = parser.parse_args(argv)
    if options.work and not work_memory.WORK.fullmatch(options.work):
        parser.error("work item must be a short alphanumeric key with optional dots, dashes or underscores")
    if options.topic is not None and options.action != "decision":
        parser.error("--topic applies only to decisions")
    if options.action != "handoff" and (options.objective is not None or options.recent_edits):
        parser.error("--objective and --recent-edits require handoff")
    if options.recent_edits and (options.path or options.selector):
        parser.error("choose explicit --path for a selector or use --recent-edits alone")
    if options.path and options.action not in {"decision", "failure", "handoff"}:
        parser.error("--path requires a decision, handoff or failure")
    if options.path and len(options.path) > (4 if options.action == "handoff" else 1):
        parser.error("provide up to four paths per handoff or one per decision or failure")
    if (options.selector is not None or options.test_result) and not (options.path or options.recent_edits):
        parser.error("--selector and --test-result require --path")
    if options.expected is not None and not options.selector:
        parser.error("--expected requires --selector")
    if options.action == "timeline" and not options.work:
        parser.error("timeline requires --work")
    if options.before and (options.action != "timeline" or options.before < 0):
        parser.error("--before requires timeline and a positive sequence number")
    if options.action == "promote" and not (options.candidate_id and options.confirm and options.session):
        parser.error("promote requires --candidate-id, --session and --confirm")
    if options.action != "promote" and (options.candidate_id or options.confirm):
        parser.error("--candidate-id and --confirm require promote")
    if options.based_on and options.action not in {"decision", "handoff", "failure"}:
        parser.error("--based-on requires a decision, handoff or failure")
    if options.explain and options.action != "context":
        parser.error("--explain requires context")
    if options.around and (options.action != "search" or not options.event_id or options.work or options.query):
        parser.error("--around requires search with only --event-id as the selector")
    if options.match == "all" and (options.action != "search" or options.event_id or not options.query.strip()):
        parser.error("--match all requires a search query")
    if options.match == "all" and not 1 <= len(re.findall(r"\w+", options.query)) <= 16:
        parser.error("--match all requires 1 to 16 search terms")
    if options.action in {"handoff", "decision", "failure", "resolve", "feedback", "outcome", "retract"} and not options.session.strip():
        parser.error("a writer or reader --session is required")
    if options.action == "prefer":
        if not options.scope or not options.key or (options.scope == "session" and not options.session):
            parser.error("prefer requires --key, --scope and a session ID for session settings")
        if options.scope in {"machine", "global"} and not _interactive():
            parser.error("cross-project preferences require an interactive terminal")
    elif options.scope or options.key:
        parser.error("--scope and --key require prefer")
    if options.task is not None:
        if (options.action != "outcome" or options.event_id or not options.condition
                or not work_memory.WORK.fullmatch(options.task) or options.query not in recall_receipts.RESULTS):
            parser.error("task runs require outcome passed|failed|unknown, --task KEY and --condition")
    elif (options.condition or options.tokens is not None or options.elapsed_ms is not None or
          options.avoided_repeats or options.avoided_retries or options.handoff):
        parser.error("task measurements require --task and --condition")
    if options.action == "alias" and not _interactive():
        parser.error("alias joins two work items, so a person must run it in an interactive terminal")
    try:
        return _run(options, parser)
    except (OSError, ValueError, sqlite3.Error):
        print(json.dumps({"status": "unavailable"}))
        return 1


def _interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def _withdraw_graph(options, result):
    """Close the session's graph facts after its history is withdrawn; both steps can be repeated."""
    try:
        from .graph_cli import withdraw_session
    except (ImportError, AttributeError):
        withdraw_session = None
    if withdraw_session:
        try:
            graph = withdraw_session(options.agent, options.session)
        except Exception as error:  # The history step is committed, so report every failure.
            graph = {"status": "failed", "reason": type(error).__name__}
        if any(value for key, value in graph.items() if key != "status") or graph.get("status") not in _GRAPH_DONE:
            result["graph"] = graph
        if graph.get("status") not in _GRAPH_DONE:
            result.setdefault("reason", "graph_withdrawal_failed")
    if "reason" in result:
        result["next"] = "The withdrawal is incomplete. Run the same command again; it can be repeated safely."


def _run(options, parser):
    reader = dict(agent=options.agent, cwd=options.cwd)
    if options.action == "resume":
        from .history_brief import resume
        result = resume(options.root, **reader, session=options.session, work=options.work)
    elif options.action == "preferences":
        result = preferences.effective(options.root, **reader, session=options.session)
    elif options.action == "prefer":
        result = preferences.edit(options.root, **reader, session=options.session, key=options.key, scope=options.scope,
                                  text=options.query, remove=options.remove) if _operator_allowed() else {"status": "denied"}
    elif options.action == "dashboard" or options.task:
        from . import effectiveness
        if options.task:
            result = effectiveness.record(options.root, **reader, session_id=options.session, task=options.task,
                                          condition=options.condition, result=options.query, tokens=options.tokens,
                                          elapsed_ms=options.elapsed_ms, avoided_repeats=options.avoided_repeats,
                                          avoided_retries=options.avoided_retries, handoff=options.handoff)
        else:
            result = effectiveness.dashboard(options.root, **reader)
    elif options.action == "timeline":
        from .continuity import _project
        policy = conversations.load_policy(options.root)
        result = []
        try:
            with history_view.reader(options.root, options.agent, policy) as view:
                place = conversations.canonical_cwd(options.root, policy, options.cwd)
                source, _ = _project(policy, options.agent, place, "")
                result = view.timeline(source, options.work, limit=options.limit, before=options.before)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            result = []
    elif options.action in ("suggest", "promote"):
        from . import candidates
        if options.action == "suggest":
            result = candidates.suggest(options.root, **reader, work=options.work, limit=options.limit)
        else:
            result = candidates.promote(options.root, **reader, session_id=options.session, work=options.work,
                                        candidate_id=options.candidate_id, confirm=options.confirm)
    elif options.action == "search":
        try:
            with history_view.reader(options.root, options.agent, conversations.load_policy(options.root)) as view:
                if options.around:
                    result = view.around(options.event_id, options.around)
                else:
                    result = view.search(query=options.query, limit=options.limit, event_id=options.event_id,
                                         work=options.work, match_all=options.match == "all")
        except (OSError, ValueError, TypeError, sqlite3.Error):
            result = []
    elif options.action == "context":
        result = {} if options.explain else None
        packet = context_for(options.root, **reader, session_id=options.session, prompt=options.query,
                             work=options.work, turn_id=options.turn, explain=result,
                             limit_bytes=HOOK_HISTORY_BYTES if options.explain else 8192)
        if not options.explain:
            print(packet)
            return 0
    elif options.action == "alternatives":
        result = conversations.alternatives(options.root, **reader, work=options.work, limit=options.limit)
    elif options.action == "resolve":
        if not options.event_id or not options.reason:
            parser.error("resolve requires --event-id and --reason")
        result = conversations.resolve(options.root, **reader, session_id=options.session,
                                       event_id=options.event_id, reason=options.reason)
    elif options.action == "check":
        if not options.event_id:
            parser.error("check requires --event-id")
        from .code_evidence import check
        result = check(options.root, **reader, event_id=options.event_id)
    elif options.action == "failures":
        result = conversations.search(options.root, agent=options.agent, query=options.query, limit=options.limit,
                                      observed=True)
    elif options.action in ("handoff", "failure", "decision", "alias"):
        kind = "alias-removed" if options.action == "alias" and options.remove else options.action
        values = {"Objective": options.objective, "State": options.state, "Next": options.next_step, "Open": options.open_loops,
                  "Decision": options.query, "Tried": options.query, "Failed because": options.reason,
                  "Command": options.command, "Entity": options.entity, "Topic": options.topic,
                  "Continues as": options.to, "No longer continues as": options.to}
        if options.recent_edits:
            from .history_brief import recent_edits
            options.path = recent_edits(options.root, **reader, session=options.session)
            if not options.path:
                parser.error("need one to four recent edits under cwd for this session, or use --path")
        if options.path is not None:
            from .code_evidence import anchor
            try:
                path = options.path[0] if len(options.path) == 1 else options.path
                values["Evidence"] = anchor(options.root, **reader, path=path, selector=options.selector,
                                            expected=options.expected, test_result=options.test_result)
            except ValueError:
                parser.error("--path requires an authorized tracked file within this checkout")
        try:
            text = work_memory.format_note(kind, options.work, values)
        except ValueError:
            parser.error("provide --work and single-line fields: handoff --state STATE --next STEP [--open LOOPS], "
                         "decision TEXT, failure ATTEMPT --reason REASON [--command COMMAND] [--entity NAME], "
                         "or alias --to OTHER-WORK (max 1024 bytes per field)")
        result = conversations.capture(options.root, agent=options.agent, turn_id="note",
                                       # One session per alias: withdrawing it closes that alias only.
                                       session_id=options.session or f"alias:{options.work}:{options.to}".casefold(),
                                       role="assistant", text=text, cwd=options.cwd, note=True, based_on=options.based_on)
        if options.action == "alias" and conversations.rebuild_needed(options.root):
            result["rebuild_needed"] = True
    elif options.action == "retract":
        if not _operator_allowed():
            print(json.dumps({"status": "denied", "reason": "operator_required"}))
            return 1
        result = conversations.retract(options.root, agent=options.agent, session_id=options.session, cwd=options.cwd)
        if result["status"] == "retracted":
            _withdraw_graph(options, result)
    elif options.action == "metrics":
        result = recall_receipts.metrics(options.root, agent=options.agent, cwd=options.cwd)
    elif options.action in ("feedback", "outcome"):
        choices = recall_receipts.RATINGS if options.action == "feedback" else recall_receipts.RESULTS
        if options.query not in choices or not options.event_id:
            parser.error(f"{options.action} requires one of {', '.join(choices)} and --event-id")
        if options.reason and options.action != "feedback":
            parser.error("--reason applies to feedback, not outcome")
        result = recall_receipts.feedback(options.root, agent=options.agent,
                                          session_id=options.session, event_ids=[options.event_id], outcome=options.query,
                                          reason=options.reason or "")
    elif options.action == "status":
        policy = conversations.load_policy(options.root)
        config = policy["agents"].get(options.agent, {}) if policy else {}
        records = conversations.search(options.root, agent=options.agent, limit=1)
        result = {"policy_available": policy is not None, "capture_enabled": config.get("capture", False),
                  "recall_enabled": config.get("recall", False), "profile": config.get("profile"),
                  "rebuild_needed": conversations.rebuild_needed(options.root),
                  "latest_visible_sequence": records[0]["seq"] if records else None,
                  "state": "history_available" if records else "disabled_empty_or_unavailable"}
    elif options.action == "import":
        if not options.file or not options.transcript_root or not options.session:
            parser.error("import requires --file, --transcript-root, and --session")
        from .conversation_ingest import ingest_file
        result = ingest_file(options.root, agent=options.agent, session_id=options.session, cwd=options.cwd,
                             path=options.file, transcript_root=options.transcript_root)
    elif options.action == "publish":
        result = (conversations.rebuild_views if options.rebuild else conversations.publish_pending)(options.root)
    else:
        from .continuity_install import wire
        result = wire(home=options.home, agent=options.agent, history_root=options.root)
    print(json.dumps(result, ensure_ascii=True, indent=2))
    if options.action == "publish" and options.rebuild:
        return int(not result)
    if options.action == "retract" and "next" in result:
        return 1
    if options.action in {"import", "handoff", "decision", "failure", "alias", "retract", "feedback", "metrics",
                          "resolve", "outcome", "check", "promote", "prefer", "dashboard"}:
        return int(result.get("status") not in {"ready", "captured", "retracted", "recorded", "ok"})
    return 0
