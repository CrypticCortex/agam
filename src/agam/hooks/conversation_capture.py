#!/usr/bin/env python3
"""Capture visible lifecycle messages; recall permitted history before a reply.

Claude and Codex edit events also feed live activity traces: PreToolUse gives an
overlap note, PostToolUse records the edit. Their start/prompt events receive
other sessions' recent edits (see activity.py). Cursor's afterFileEdit records too,
and its other events refresh a rule file instead (see cursor_activity.py).

Before a shell command, a matching note about a failed approach is shown. Claude's
failed commands are recorded as observations (see failures.py).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

try:
    from agam import activity, conversations, cursor_activity, recall_receipts, repo_identity
    from agam.continuity import HOOK_HISTORY_BYTES, context_for
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import activity
    import conversations
    import cursor_activity
    import recall_receipts
    import repo_identity
    from continuity import HOOK_HISTORY_BYTES, context_for

try:
    # From the same place as conversations. `agam history wire` reports it when it is missing.
    failures = importlib.import_module(conversations.__name__.replace("conversations", "failures"))
except ImportError:
    failures = None


_EVENTS = {
    "claude": ("SessionStart", "UserPromptSubmit", "Stop", "prompt_id", "session_id"),
    "codex": ("SessionStart", "UserPromptSubmit", "Stop", "turn_id", "session_id"),
    "cursor": ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse", "generation_id", "conversation_id"),
}


# Agents whose tool events record activity traces and whose start/prompt events read them.
# Cursor is absent: its hook injection is unreliable (see cursor_stop.py), so it has its own
# edit event and reads the traces from a rule file.
_ACTIVITY_AGENTS = ("claude", "codex")
# A Write or patch payload holds the whole new file (and PostToolUse adds the tool response).
_MAX_EDIT_PAYLOAD_BYTES = 64 * 1024 * 1024
# Tool payloads carry file content or a whole script, so only they may exceed the conversation limit.
_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "afterFileEdit")


def _edit(payload, *, event, agent, root, session, cwd):
    """PreToolUse: advisory overlap note. PostToolUse or afterFileEdit: record the trace.

    Recording waits for PostToolUse, so an edit that a permission prompt or
    another hook stops is never announced. Nothing here blocks an edit.
    """
    paths = activity.edited_paths(agent, payload)
    if not paths:
        return {}
    if event in ("PostToolUse", "afterFileEdit"):
        try:
            activity.record_edits(root, agent=agent, session_id=session, cwd=cwd, paths=paths)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pass
        return {}
    try:
        note = activity.overlap_for(root, agent=agent, session_id=session, cwd=cwd, paths=paths)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        note = ""
    try:
        module = "agam.code_evidence" if conversations.__package__ else "code_evidence"
        hint = importlib.import_module(module).before_edit(root, agent=agent, session=session, cwd=cwd, paths=paths)
        note = "\n".join(part for part in (note, hint) if part)
    except (ImportError, OSError, ValueError, TypeError, sqlite3.Error):
        pass  # An unavailable code reference must not suppress an overlap warning.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}} if note else {}


def _command(payload):
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return command if payload.get("tool_name") == "Bash" and isinstance(command, str) else ""


def _advice(payload, *, agent, root, session, cwd):
    """A note about a failed approach that starts like this command. Never blocks it."""
    command = _command(payload)
    if not command or failures is None:
        return {}
    try:
        note = failures.advice(root, agent=agent, session_id=session, cwd=cwd, command=command)
    except Exception:  # Advice is optional, so no fault in it may reach the command.
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}} if note else {}


def _observe(payload, *, agent, root, session, turn, cwd):
    """Record a command that ran and failed. An interrupt, or an error with no exit code, is not one."""
    command, error = _command(payload), payload.get("error")
    exit_line = re.match(r"Exit code \d+(?=\s|$)", error) if isinstance(error, str) else None
    if command and exit_line and not payload.get("is_interrupt") and failures is not None:
        try:
            # Only the exit code: the rest is command output, which is not part of the observation.
            failures.observe(root, agent=agent, session_id=session, turn_id=turn, cwd=cwd,
                             command=command, error=exit_line[0])
        except Exception:
            pass
    return {}


def _live(root, *, agent, session, cwd, prompt, fresh):
    if agent not in _ACTIVITY_AGENTS:
        return ""
    try:
        return activity.context_for(root, agent=agent, session_id=session, cwd=cwd, prompt=prompt, fresh=fresh)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return ""


def _outside_every_source(policy, cwd):
    """Silent denial only for an absolute directory under no configured source root, whatever its writers."""
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    cwd = os.path.normpath(cwd)
    return not any(cwd == source["root"] or cwd.startswith(source["root"].rstrip(os.sep) + os.sep)
                   for source in policy["sources"].values())


def handle(payload, *, agent, root):
    if agent not in _EVENTS or not isinstance(payload, dict):
        return {}
    start, prompt_event, response_event, turn_key, session_key = _EVENTS[agent]
    event = payload.get("hook_event_name")
    edit = event == "afterFileEdit" if agent == "cursor" else event in ("PreToolUse", "PostToolUse")
    failed = event == "PostToolUseFailure" and agent == "claude"
    if event not in (start, prompt_event, response_event) and not edit and not failed:
        return {}
    if agent == "cursor" and not edit:
        # Before the policy check: a policy that no longer loads must also remove the rule.
        cursor_activity.refresh(root, session_id=payload.get(session_key), workspaces=payload.get("workspace_roots"))
    policy = conversations.load_policy(root)
    if policy is None:
        return {}
    settings = policy["agents"].get(agent, {})
    session = payload.get(session_key, "")
    cwd = payload.get("cwd", "")
    if agent == "cursor" and not cwd:
        roots = payload.get("workspace_roots", [])
        cwd = roots[0] if isinstance(roots, list) and len(roots) == 1 else ""
    # Conversation history follows the repository. Activity keeps the real directory: the same
    # relative path in two checkouts is a different file.
    place = repo_identity.canonical_cwd(root, policy, cwd)
    if failed:
        call = payload.get("tool_use_id")
        turn = payload.get(turn_key, "")
        if isinstance(call, str) and call:
            turn = conversations._digest([turn, call])
        return _observe(payload, agent=agent, root=root, session=session, turn=turn, cwd=place)
    if event == "PreToolUse" and payload.get("tool_name") == "Bash":
        return _advice(payload, agent=agent, root=root, session=session, cwd=cwd)
    if event == "PostToolUse" and payload.get("tool_name") == "Bash":
        response = payload.get("tool_response")
        code = response.get("exit_code") if isinstance(response, dict) else None
        if (agent == "claude" and type(code) is int and code == 0 and failures is not None
                and not payload.get("is_interrupt") and not payload.get("error") and settings.get("capture")):
            try:
                failures.observe_success(root, agent=agent, session_id=session, turn_id=payload.get(turn_key, ""),
                                         cwd=place, command=_command(payload))
            except (OSError, ValueError, TypeError, sqlite3.Error):
                pass
        return {}
    if edit:
        return _edit(payload, event=event, agent=agent, root=root, session=session, cwd=cwd)
    output = {}
    if event in (prompt_event, response_event) and settings.get("capture"):
        turn = payload.get(turn_key)
        body = payload.get("prompt") if event == prompt_event else payload.get("text" if agent == "cursor" else "last_assistant_message")
        if not isinstance(turn, str) or not turn:
            output["systemMessage"] = "Agam capture incomplete: stable_turn_id_missing. Retain the source transcript for recovery."
        else:
            result = conversations.capture(root, agent=agent, session_id=session, turn_id=turn,
                                           role="user" if event == prompt_event else "assistant", text=body, cwd=place)
            if event == response_event and result["status"] == "ready":
                try:
                    recall_receipts.record_citations(root, agent=agent, session_id=session, text=body)
                except (OSError, TypeError, ValueError, sqlite3.Error):
                    pass
            if result["status"] not in ("ready", "disabled") and not (result["status"] == "denied" and _outside_every_source(policy, place)):
                output["systemMessage"] = "Agam capture state: " + result["status"] + "; " + result.get("reason", "publication_pending")
    if event in (start, prompt_event):
        # Cursor drops beforeSubmitPrompt context, so never count it as injected.
        receipt = "start" if event == start else payload.get(turn_key, "")
        packet = "" if agent == "cursor" and event == prompt_event else context_for(
            root, agent=agent, session_id=session, cwd=cwd, prompt=payload.get("prompt", ""),
            limit_bytes=HOOK_HISTORY_BYTES, turn_id=receipt,
        )
        live = _live(root, agent=agent, session=session, cwd=cwd, prompt=payload.get("prompt", ""), fresh=event == start)
        packet = "\n".join(part for part in (packet, live) if part)
        if agent == "cursor":
            if event == start and packet:
                output["additional_context"] = packet
            if event == prompt_event:
                output["continue"] = True
                if "systemMessage" in output:
                    output["user_message"] = output.pop("systemMessage")
        elif packet:
            output["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": packet}
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", choices=sorted(_EVENTS), required=True)
    parser.add_argument("--history-root", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(_MAX_EDIT_PAYLOAD_BYTES + 1)
        if len(raw) > _MAX_EDIT_PAYLOAD_BYTES:
            raise ValueError("payload_too_large")
        payload = json.loads(raw)
        tool = isinstance(payload, dict) and payload.get("hook_event_name") in _TOOL_EVENTS
        if not tool and len(raw) > conversations.MAX_TEXT_BYTES + 65536:
            raise ValueError("payload_too_large")
        result = handle(payload, agent=arguments.agent, root=arguments.history_root)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        print("Agam continuity incomplete: capture or recall unavailable.", file=sys.stderr)
        result = {"systemMessage": "Agam continuity unavailable; do not assume this turn was remembered."}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
