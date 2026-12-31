"""History operations with explicit reader and writer boundaries."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import conversations, history_view, recall_receipts, work_memory
from .cli_common import _operator_allowed
from .continuity import HOOK_HISTORY_BYTES, context_for


# Statuses of graph_cli.withdraw_session that leave nothing to repeat.
_GRAPH_DONE = frozenset({"withdrawn", "ok", "missing"})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agam history")
    parser.add_argument("action", choices=("search", "context", "status", "import", "publish", "wire",
                                              "handoff", "decision", "failure", "failures", "alias", "retract",
                                              "metrics", "feedback", "outcome", "alternatives", "resolve", "check"))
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
    parser.add_argument("--path", help="Anchor a decision or failure to a tracked file relative to the current directory.")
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
    parser.add_argument("--remove", action="store_true", help="Close the alias from --work to --to.")
    parser.add_argument("--rebuild", action="store_true",
                        help="With publish: recreate the authorized views after a policy change or upgrade.")
    parser.add_argument("--turn", default="", help="Stable turn ID for a measured context packet.")
    options = parser.parse_args(argv)
    if options.work and not work_memory.WORK.fullmatch(options.work):
        parser.error("work item must be a short alphanumeric key with optional dots, dashes or underscores")
    if options.topic is not None and options.action != "decision":
        parser.error("--topic applies only to decisions")
    if options.path is not None and options.action not in {"decision", "failure"}:
        parser.error("--path requires a decision or failure")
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
    if options.action == "search":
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
        values = {"State": options.state, "Next": options.next_step, "Open": options.open_loops,
                  "Decision": options.query, "Tried": options.query, "Failed because": options.reason,
                  "Command": options.command, "Entity": options.entity, "Topic": options.topic,
                  "Continues as": options.to, "No longer continues as": options.to}
        if options.path is not None:
            from .code_evidence import anchor
            try:
                values["Evidence"] = anchor(options.root, **reader, path=options.path)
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
                          "resolve", "outcome", "check"}:
        return int(result.get("status") not in {"ready", "captured", "retracted", "recorded", "ok"})
    return 0
