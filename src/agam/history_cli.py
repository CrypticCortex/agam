"""History operations with explicit reader and writer boundaries."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import conversations
from .continuity import context_for


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agam history")
    parser.add_argument("action", choices=("search", "context", "status", "import", "publish", "wire"))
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
    options = parser.parse_args(argv)
    if options.action == "search":
        result = conversations.search(options.root, agent=options.agent, query=options.query, limit=options.limit, event_id=options.event_id)
    elif options.action == "context":
        print(context_for(options.root, agent=options.agent, session_id=options.session, cwd=options.cwd, prompt=options.query))
        return 0
    elif options.action == "status":
        policy = conversations.load_policy(options.root)
        config = policy["agents"].get(options.agent, {}) if policy else {}
        records = conversations.search(options.root, agent=options.agent, limit=1)
        result = {"policy_available": policy is not None, "capture_enabled": config.get("capture", False),
                  "recall_enabled": config.get("recall", False), "profile": config.get("profile"),
                  "latest_visible_sequence": records[0]["seq"] if records else None,
                  "state": "history_available" if records else "disabled_empty_or_unavailable"}
    elif options.action == "import":
        if not options.file or not options.transcript_root or not options.session:
            parser.error("import requires --file, --transcript-root, and --session")
        from .conversation_ingest import ingest_file
        result = ingest_file(options.root, agent=options.agent, session_id=options.session, cwd=options.cwd,
                             path=options.file, transcript_root=options.transcript_root)
    elif options.action == "publish":
        result = conversations.publish_pending(options.root)
    else:
        from .continuity_install import wire
        result = wire(home=options.home, agent=options.agent, history_root=options.root)
    print(json.dumps(result, ensure_ascii=True, indent=2))
    # ingest_file succeeds only as "ready" (published) or "captured" (stored, publication pending).
    return 1 if options.action == "import" and result.get("status") not in ("ready", "captured") else 0
