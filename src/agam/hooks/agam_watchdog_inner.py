#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# ///
"""Process one session on the host or in the configured container.
Reads one queue entry (JSON) from stdin. Drives graph-update, work-log (haiku),
agam-sync (sonnet), apply-proposals, and agam-lint in sequence.

Emits a single JSON row per event to $AGAM_HOME/.watchdog-log.

Environment variables:
    AGAM_HOME           Sidecar state dir (default: AGAM_DATA_HOME or ~/.agam).
                        Holds .watchdog-log, .processed-sessions.jsonl,
                        .work-log-written.jsonl.
    AGAM_PROMPTS_DIR    Directory holding work-log.txt and agam-sync.txt
                        prompt templates. Default: $AGAM_HOME/prompts.
    AGAM_WORK_LOG       Work log markdown file (default: ~/.claude/work-log.md).
    AGAM_HOOKS_DIR      Dir holding graph_update.py sibling hook.
                        Default: directory of this script.
    AGAM_TOOLS_DIR      Dir holding apply_proposals.py + agam_lint.py.
                        Default: ../tools relative to this script.
"""

import datetime
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import deque


HOME = pathlib.Path(os.path.expanduser("~"))

AGAM_HOME = pathlib.Path(
    os.environ.get("AGAM_HOME")
    or os.environ.get("AGAM_DATA_HOME")
    or str(HOME / ".agam")
)
PROMPTS = pathlib.Path(
    os.environ.get("AGAM_PROMPTS_DIR", str(AGAM_HOME / "prompts"))
)
WORK_LOG_PATH = pathlib.Path(
    os.environ.get("AGAM_WORK_LOG", str(HOME / ".claude" / "work-log.md"))
)

_SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
HOOKS = pathlib.Path(
    os.environ.get("AGAM_HOOKS_DIR", str(_SCRIPT_DIR))
)
TOOLS = pathlib.Path(
    os.environ.get("AGAM_TOOLS_DIR", str(_SCRIPT_DIR.parent / "tools"))
)

LOG = AGAM_HOME / ".watchdog-log"
PROCESSED = AGAM_HOME / ".processed-sessions.jsonl"
WORK_LOG_WRITTEN = AGAM_HOME / ".work-log-written.jsonl"


# Top-level event types that carry no proposal-relevant signal. They hold
# attachments, git snapshots, queue bookkeeping, UI title management. Sonnet
# does not need any of them to write proposals. Drop entirely.
_DROP_TOPLEVEL_TYPES = {
    "attachment", "file-history-snapshot", "queue-operation",
    "last-prompt", "custom-title", "permission-mode", "agent-name",
    "ai-title", "system",
}

# Top-level metadata keys to keep. Everything else is internal plumbing
# (uuids, parentUuid, requestId, hook bookkeeping, snapshot data, etc.)
# that adds bytes without aiding proposal generation.
_KEEP_TOPLEVEL_KEYS = {"type", "timestamp", "message", "gitBranch", "cwd"}

# message.* keys to keep. Everything else is API metadata (model, usage,
# stop_reason, container, context_management).
_KEEP_MESSAGE_KEYS = {"role", "content"}

# Per-block content types within message.content[] -- drop entirely.
_DROP_BLOCK_TYPES = {"image"}

# Caps for content that can balloon. Sonnet needs to know WHAT a tool did,
# not the entire payload it returned.
_TOOL_RESULT_CAP = 600
_TOOL_USE_INPUT_CAP = 800

# Sliding-window size for pre-cutoff context. On continuation runs we keep
# the last N events from BEFORE since_iso so sonnet can link new turns to
# their immediate antecedents (the M1<->M14 lesson-linkage case). Pure
# delta loses that context. Matches Mem0's m=10 default.
_CONTEXT_WINDOW_SIZE = 10


def _parse_iso_timestamp(value: object) -> datetime.datetime | None:
    """Parse an ISO timestamp as an aware UTC datetime.

    Codex rollout snapshots use ``Z`` while other producers may use an
    explicit offset (including ``+00:00``). Older Agam/Claude transcripts
    can contain zone-less ISO values; interpret those as UTC so classification
    is deterministic and does not depend on the watchdog host's timezone.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    timestamp = value.strip()
    if timestamp[-1:] in {"Z", "z"}:
        timestamp = timestamp[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _compact_block(block: dict) -> dict | None:
    """Compact a single message.content[] block. Return None to drop it."""
    btype = block.get("type", "")
    if btype in _DROP_BLOCK_TYPES:
        return None
    if btype == "thinking":
        return {"type": "thinking", "thinking": block.get("thinking", "")}
    if btype == "tool_use":
        inp = block.get("input")
        if isinstance(inp, dict):
            new_inp = {}
            for k, v in inp.items():
                if isinstance(v, str) and len(v) > _TOOL_USE_INPUT_CAP:
                    new_inp[k] = v[:_TOOL_USE_INPUT_CAP] + f"...[+{len(v) - _TOOL_USE_INPUT_CAP}]"
                else:
                    new_inp[k] = v
        elif isinstance(inp, str) and len(inp) > _TOOL_USE_INPUT_CAP:
            new_inp = inp[:_TOOL_USE_INPUT_CAP] + f"...[+{len(inp) - _TOOL_USE_INPUT_CAP}]"
        else:
            new_inp = inp
        return {"type": "tool_use", "name": block.get("name"), "input": new_inp}
    if btype == "tool_result":
        c = block.get("content")
        out = {"type": "tool_result"}
        if block.get("is_error"):
            out["is_error"] = True
        if isinstance(c, str):
            out["content"] = (c[:_TOOL_RESULT_CAP] + f"...[+{len(c) - _TOOL_RESULT_CAP}]") if len(c) > _TOOL_RESULT_CAP else c
        elif isinstance(c, list):
            new_c = []
            for sub in c:
                if isinstance(sub, dict) and sub.get("type") == "text":
                    t = sub.get("text", "")
                    if len(t) > _TOOL_RESULT_CAP:
                        new_c.append({"type": "text", "text": t[:_TOOL_RESULT_CAP] + f"...[+{len(t) - _TOOL_RESULT_CAP}]"})
                    else:
                        new_c.append({"type": "text", "text": t})
                elif isinstance(sub, dict) and sub.get("type") == "image":
                    continue
            out["content"] = new_c
        else:
            out["content"] = c
        return out
    if btype == "text":
        return {"type": "text", "text": block.get("text", "")}
    return block


def _compact_event(event: dict) -> dict | None:
    """Return a compacted event, or None if the entire event should be dropped."""
    t = event.get("type", "")
    if t in _DROP_TOPLEVEL_TYPES:
        return None

    out = {k: event[k] for k in _KEEP_TOPLEVEL_KEYS if k in event}

    msg = event.get("message")
    if isinstance(msg, dict):
        new_msg = {k: msg[k] for k in _KEEP_MESSAGE_KEYS if k in msg}
        content = msg.get("content")
        if isinstance(content, list):
            new_content = []
            for block in content:
                if not isinstance(block, dict):
                    new_content.append(block)
                    continue
                compacted = _compact_block(block)
                if compacted is not None:
                    new_content.append(compacted)
            new_msg["content"] = new_content
        elif isinstance(content, str):
            new_msg["content"] = content
        out["message"] = new_msg

    return out


def _slice_transcript_for_sonnet(
    jsonl_path: str,
    since_iso: str,
    sid: str,
    *,
    max_bytes: int = 4 * 1024 * 1024,
) -> tuple[str, int, int]:
    """Return (path, window_count, delta_count) for sonnet.

    Strategy: field-level compaction + sliding-window cutoff. On continuation
    runs we drop events that fall below `since_iso` EXCEPT for the last
    _CONTEXT_WINDOW_SIZE pre-cutoff events, which are preserved so sonnet
    can link new turns to their immediate antecedents. On fresh runs the
    window is empty and every event passes through.

    Compaction drops (regardless of cutoff):
      - top-level event types with no proposal signal (attachment,
        file-history-snapshot, queue-operation, custom-title, last-prompt,
        permission-mode, agent-name, ai-title, system)
      - top-level metadata noise (uuid, parentUuid, sessionId, requestId,
        hookCount, hookInfos, etc.)
      - message-level API metadata (model, usage, stop_reason, container)
      - image blocks; thinking-block signature; tool_use id+caller;
        tool_result tool_use_id
      - tool_result content capped to 600 chars + tool_use input strings
        capped to 800 chars

    Returns the compacted file path (or the original if no work was needed),
    plus counts of how many events fell in the window vs the delta. Counts
    are 0 when the original is returned unchanged.
    """
    try:
        size = os.path.getsize(jsonl_path)
    except OSError:
        return jsonl_path, 0, 0

    cutoff_str = since_iso if since_iso and since_iso != "SESSION-START" else None
    cutoff_at = _parse_iso_timestamp(cutoff_str)
    if size <= max_bytes and cutoff_str is None:
        return jsonl_path, 0, 0

    # mkstemp gives a 0600 file at an unguessable path under $TMPDIR, closing
    # the symlink-clobber race that a predictable /tmp/<sid> name would carry.
    # The sid is kept in the prefix purely for human debugging of /tmp.
    fd, tmp_name = tempfile.mkstemp(prefix=f"agam-sync-slice-{sid}-", suffix=".jsonl")
    os.close(fd)
    out_path = pathlib.Path(tmp_name)
    window: deque[str] = deque(maxlen=_CONTEXT_WINDOW_SIZE)
    delta_lines: list[str] = []
    try:
        with open(jsonl_path, errors="replace") as f:
            for raw in f:
                if not raw.strip():
                    continue
                try:
                    e = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                compacted = _compact_event(e)
                if compacted is None:
                    continue
                line = json.dumps(compacted) + "\n"
                event_at = _parse_iso_timestamp(compacted.get("timestamp"))
                if (
                    cutoff_at is not None
                    and event_at is not None
                    and event_at < cutoff_at
                ):
                    window.append(line)
                else:
                    delta_lines.append(line)

        out_path.write_text("".join(window) + "".join(delta_lines))
        return str(out_path), len(window), len(delta_lines)
    except OSError:
        # mkstemp already created the file -- don't leak it on early exit.
        out_path.unlink(missing_ok=True)
        return jsonl_path, 0, 0


def log(session_id: str, event: str, **kw) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.time(), "session_id": session_id, "event": event, **kw}
    with open(LOG, "a") as f:
        f.write(json.dumps(row) + "\n")


def fill(template: pathlib.Path, **vars: str) -> str:
    text = template.read_text()
    for k, v in vars.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


# Which LLM CLI drives enrichment. Set by agam_watchdog.sh's host probe:
# claude, cursor-agent, or codex (in that default preference order).
LLM_CLI = os.environ.get("AGAM_LLM_CLI", "claude")
LLM_CLI_PATH = os.environ.get("AGAM_LLM_CLI_PATH", "").strip()

# Graph-only mode: do the deterministic graph_update and skip the LLM layer
# (work-log + agam-sync). Set this where the agent CLI can't write files in
# headless mode (e.g. host `claude -p`), so we enrich the graph without burning
# tokens on model calls that can't persist their output.
GRAPH_ONLY = os.environ.get("AGAM_GRAPH_ONLY", "").strip() == "1"


WORK_LOG_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "body": {"type": "string"},
    },
    "required": ["body"],
    "additionalProperties": False,
}


def _object_array(properties: dict) -> dict:
    """Return a strict structured-output schema for an array of objects."""
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


PROPOSALS_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "signals": {"type": "array", "items": {"type": "string"}},
        "thisai_projects": _object_array({
            "name": {"type": "string"},
            "note": {"type": "string"},
        }),
        "thisai_goals": _object_array({
            "name": {"type": "string"},
            "note": {"type": "string"},
        }),
        "memory": _object_array({
            "filename": {"type": "string"},
            "type": {"type": "string", "enum": ["user", "feedback", "project", "reference"]},
            "description": {"type": "string"},
            "content": {"type": "string"},
        }),
        "lesson": _object_array({
            "title": {"type": "string"},
            "severity": {"type": "string", "enum": ["high", "medium", "low"]},
            "body": {"type": "string"},
        }),
        "insight": _object_array({
            "title": {"type": "string"},
            "body": {"type": "string"},
        }),
        "correction": _object_array({
            "title": {"type": "string"},
            "body": {"type": "string"},
        }),
        "obsolete": _object_array({
            "name": {"type": "string"},
            "reason": {"type": "string"},
        }),
    },
    "required": [
        "signals", "thisai_projects", "thisai_goals", "memory", "lesson",
        "insight", "correction", "obsolete",
    ],
    "additionalProperties": False,
}


def _run_codex(
    prompt: str,
    *,
    timeout: int,
    output_schema: dict | None,
) -> subprocess.CompletedProcess:
    """Run a non-persistent, read-only Codex enrichment turn.

    Hooks are disabled so the watchdog's own model call cannot enqueue another
    watchdog item. The prompt is sent on stdin instead of argv, and the final
    response is constrained with a temporary JSON Schema when supplied.
    """
    schema_path: pathlib.Path | None = None
    args = [
        LLM_CLI_PATH or "codex", "exec",
        "--ephemeral",
        "--disable", "hooks",
        "--sandbox", "read-only",
        "--skip-git-repo-check",
        "--color", "never",
        "--cd", str(AGAM_HOME),
    ]
    if output_schema is not None:
        fd, name = tempfile.mkstemp(prefix="agam-codex-schema-", suffix=".json")
        schema_path = pathlib.Path(name)
        with os.fdopen(fd, "w") as f:
            json.dump(output_schema, f)
        args.extend(["--output-schema", str(schema_path)])
    args.append("-")
    try:
        return subprocess.run(
            args,
            input=prompt,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    finally:
        if schema_path is not None:
            schema_path.unlink(missing_ok=True)


def run_claude(
    prompt: str,
    *,
    model: str,
    timeout: int,
    output_schema: dict | None = None,
) -> subprocess.CompletedProcess:
    """Run the enrichment prompt through whichever agent CLI is available.

    claude: prompt as a positional argument, --model honored (haiku/sonnet slugs).
    cursor-agent: prompt as a positional arg, --force for headless file writes.
      Cursor uses its own model names, so we let it pick its default rather than
      passing a claude-specific slug.
    codex: prompt on stdin, default Codex model, read-only ephemeral execution,
      hooks disabled, and optional structured final output.
    """
    if LLM_CLI == "cursor-agent":
        return subprocess.run(
            [LLM_CLI_PATH or "cursor-agent", "-p", "--force", "--output-format", "text", prompt],
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    if LLM_CLI == "codex":
        return _run_codex(prompt, timeout=timeout, output_schema=output_schema)
    # Pass the prompt as a positional argument, not stdin. Host `claude -p`
    # rejects piped stdin in some builds ("Input must be provided ... when using
    # --print"); the positional form works on host and in containers alike.
    return subprocess.run(
        [
            LLM_CLI_PATH or "claude", "-p", prompt,
            "--disable-slash-commands",
            "--permission-mode", "acceptEdits",
            "--model", model,
        ],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _decode_codex_object(stdout: str) -> dict | None:
    """Decode Codex's schema-constrained final stdout defensively."""
    try:
        value = json.loads(stdout)
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _materialize_codex_work_log(stdout: str, target: pathlib.Path) -> bool:
    """Write Codex's structured journal body for the existing append path."""
    value = _decode_codex_object(stdout)
    body = value.get("body") if value is not None else None
    if not isinstance(body, str) or not body.strip():
        return False
    try:
        target.write_text(body.strip())
        return True
    except OSError:
        return False


def _materialize_codex_proposals(stdout: str, target: pathlib.Path) -> bool:
    """Write validated structured proposals for the existing applier."""
    value = _decode_codex_object(stdout)
    expected = set(PROPOSALS_OUTPUT_SCHEMA["properties"])
    if value is None or set(value) != expected:
        return False
    if any(not isinstance(value[key], list) for key in expected):
        return False
    try:
        target.write_text(json.dumps(value, ensure_ascii=True, indent=2) + "\n")
        return True
    except OSError:
        return False


def _latest_mtime_for_sid(path: pathlib.Path, sid: str) -> float:
    if not path.exists():
        return 0.0
    latest = 0.0
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("session_id") != sid:
            continue
        mtime = row.get("processed_mtime") or 0
        if mtime > latest:
            latest = mtime
    return latest


def _compute_cutoff(
    sid: str,
    *,
    processed_path: pathlib.Path = PROCESSED,
    work_log_path: pathlib.Path = WORK_LOG_WRITTEN,
) -> tuple[str, str]:
    """Return (since_iso, mode) for a given session_id.

    Scans TWO files for prior activity:
    - .processed-sessions.jsonl: full-flow completions
    - .work-log-written.jsonl:   partial completions (haiku appended to
                                 work-log.md but sonnet/apply may have died)

    Takes the MAX mtime across both. This protects against kill-mid-drain
    duplication: if haiku finishes + appends but the drain dies before sonnet,
    the sidecar still records the append, so the next retry's _compute_cutoff
    returns a cutoff >= the append point. Haiku's delta mode then sees no new
    content and emits SKIP, avoiding a duplicate work-log entry.
    """
    latest = max(
        _latest_mtime_for_sid(processed_path, sid),
        _latest_mtime_for_sid(work_log_path, sid),
    )
    if latest == 0:
        return "SESSION-START", "fresh"
    since_iso = (
        datetime.datetime.fromtimestamp(latest, tz=datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    return since_iso, "continuation"


def _record_work_log_written(sid: str, transcript_path: str) -> None:
    """Write a marker row to .work-log-written.jsonl right after a successful append.
    Used by _compute_cutoff to avoid duplicate work-log entries on mid-drain kill+retry."""
    WORK_LOG_WRITTEN.parent.mkdir(parents=True, exist_ok=True)
    try:
        pm = int(os.path.getmtime(transcript_path))
    except OSError:
        pm = int(time.time())
    row = {
        "session_id": sid,
        "transcript_path": transcript_path,
        "ts": time.time(),
        "processed_mtime": pm,
    }
    with open(WORK_LOG_WRITTEN, "a") as f:
        f.write(json.dumps(row) + "\n")


def _append_work_log(body_path: pathlib.Path, project: str, today: str, now: str, sid: str, *, mode: str = "fresh") -> bool:
    """Mechanically append haiku's body text to the work log with date/time header.
    The real ~/.claude/ tree is a protected-file scope for claude-p, but plain
    Python writes are fine.

    mode="fresh":        first time logging this session
    mode="continuation": re-processing a session that already has a log entry;
                         header gets "(continued)" suffix and content is the delta only.

    Returns True if content was actually appended, False if skipped (SKIP sentinel / empty body).
    Caller uses the return value to decide whether to write a sidecar marker.
    """
    body = body_path.read_text().strip()
    if not body or body.strip().upper() == "SKIP":
        log(sid, "work-log-skip", reason="trivial-session" if body else "empty")
        return False
    target = WORK_LOG_PATH
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Work Log\n\nPersonal record of what I worked on across Claude sessions.\n\n")
    existing = target.read_text()
    day_header = f"## {today}"
    suffix = " (continued)" if mode == "continuation" else ""
    if day_header in existing:
        snippet = f"\n### {now} | {project}{suffix}\n\n{body}\n"
    elif mode == "continuation":
        snippet = f"\n---\n\n## {today}\n\n### {now} | {project}{suffix}\n\n{body}\n"
    else:
        snippet = f"\n---\n\n## {today} | {project} | {now}\n\n{body}\n"
    with open(target, "a") as f:
        f.write(snippet)
    log(sid, "work-log-appended", project=project, bytes=len(snippet), mode=mode)
    return True


def _claim_markdown(agent: str, sid: str, entries: list) -> bool:
    """Record Markdown titles for this session. False when it was withdrawn.

    Raises sqlite3.Error when the graph cannot answer, so the caller can retry.
    """
    kg = os.environ.get("AGAM_KG_PATH")
    if not kg or not os.path.exists(kg):
        return True
    sys.path.insert(0, str(TOOLS))
    try:
        from graph_sources import claim_markdown, known_source
    except ImportError:
        return True  # Tools from before withdrawal existed.
    finally:
        sys.path.remove(str(TOOLS))
    source = known_source(agent, sid)
    return source is None or claim_markdown(kg, source, entries) is not None


JSON_SCHEMA_HINT = """

## Output format

After completing analysis, write a JSON file to {proposals_path} with this exact schema:

```json
{
  "signals": ["BUILT"],
  "thisai_projects": [{"name": "Project Name", "note": "progress note"}],
  "thisai_goals": [{"name": "Goal Name", "note": "progress note"}],
  "memory": [{"filename": "x.md", "type": "user|feedback|project|reference", "description": "hook", "content": "body"}],
  "lesson": [{"title": "Short title", "severity": "high|medium|low", "body": "[lesson] **Title.** Explanation. Source: DATE session."}],
  "insight": [{"title": "Short title", "body": "[insight] **Title.** Explanation. Source: DATE session."}],
  "correction": [{"title": "Short title", "body": "[correction] **Title** (DATE). Summary."}],
  "obsolete": [{"name": "entity-name", "reason": "why no longer current"}]
}
```

Use one of the listed options for each type or severity. Omit empty arrays.
If there are no proposals, write {}. Only write the requested JSON file.
"""


def _transcript_path(path: str) -> str:
    """Queue paths use the host home. Translate only known agent mounts."""
    host = os.environ.get("AGAM_CONTAINER_HOST_HOME")
    if host:
        for agent_dir in (".claude", ".cursor", ".codex"):
            prefix = os.path.join(host, agent_dir, "")
            if path.startswith(prefix):
                return "/home/node/" + agent_dir + "/" + path[len(prefix):]
    return path


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print("no entry on stdin", file=sys.stderr)
        return 2
    entry = json.loads(raw)
    sid = entry.get("session_id", "unknown")
    transcript = _transcript_path(entry.get("transcript_path", ""))
    cwd = entry.get("cwd", "")
    agent = entry.get("agent", "unknown")
    project = pathlib.Path(cwd).name or "unknown"
    is_codex = LLM_CLI == "codex"

    log(sid, "start", transcript=transcript, cwd=cwd)

    # Step a: graph-update (pure Python, no LLM). This is the durable enrichment
    # floor -- it writes entities/relationships + source-agent provenance with no
    # model call, so it works even on a host where `claude -p` can't write files.
    graph_update = HOOKS / "graph_update.py"
    graph_update_ok = False
    if graph_update.exists():
        try:
            r = subprocess.run(
                [str(graph_update)],
                input=json.dumps({
                    "session_id": sid,
                    "transcript_path": transcript,
                    "agent": agent,
                }),
                text=True,
                timeout=30,
                check=False,
            )
            graph_update_ok = (r.returncode == 0)
            log(sid, "graph-update-done", rc=r.returncode)
        except subprocess.TimeoutExpired:
            log(sid, "graph-update-timeout")
    else:
        log(sid, "graph-update-missing")

    # Graph-only mode stops here: deterministic enrichment done, skip the LLM
    # layer entirely (no token spend).
    if GRAPH_ONLY:
        log(sid, "graph-only-done", graph_update_ok=graph_update_ok)
        return 0 if graph_update_ok else 1

    # A withdrawn session's transcript may still be queued. Stop before the
    # models read it. The writes below check again, because this can take minutes.
    try:
        if not _claim_markdown(agent, sid, []):
            log(sid, "source-withdrawn")
            return 0
    except sqlite3.Error as error:
        log(sid, "withdrawal-check-failed", error=str(error))
        return 1

    today = time.strftime("%Y-%m-%d")
    now = time.strftime("%H:%M")

    # Step b: work-log (haiku). Haiku writes body to /tmp; we append here.
    # The work log file is a protected "sensitive file" for claude-p even
    # with acceptEdits -- mechanical Python append bypasses that.
    since_iso, cutoff_mode = _compute_cutoff(sid)
    log(sid, "cutoff", since_iso=since_iso, mode=cutoff_mode)
    # mkstemp: 0600 file at an unguessable path so a pre-planted symlink at a
    # predictable /tmp/work-log-entry-<sid>.md can't redirect haiku's write.
    _wfd, _wname = tempfile.mkstemp(prefix=f"work-log-entry-{sid}-", suffix=".md")
    os.close(_wfd)
    wlog_out = pathlib.Path(_wname)
    wlog_prompt = fill(
        PROMPTS / "work-log.txt",
        JSONL_PATH=transcript,
        PROJECT_NAME=project,
        SESSION_ID=sid,
        CONTEXT_SUMMARY="(watchdog: derive context from transcript)",
        SESSION_SIGNALS="AUTO",
        DATE=today,
        TIME=now,
        OUTPUT_PATH="read-only" if is_codex else str(wlog_out),
        WORK_LOG_PATH=WORK_LOG_PATH,
        SINCE_ISO=since_iso,
    )
    if is_codex:
        wlog_prompt += "\nDo not write files. Return JSON with the entry or SKIP in the body field."
    else:
        wlog_prompt += (
            "\nAlways write OUTPUT_PATH, exactly once. Write only the entry, or the "
            "single word SKIP with no punctuation or explanation."
        )
    work_log_ok = False
    try:
        r = run_claude(
            wlog_prompt,
            model="claude-haiku-4-5",
            timeout=180,
            output_schema=WORK_LOG_OUTPUT_SCHEMA if is_codex else None,
        )
        codex_output_ok = True
        if is_codex:
            codex_output_ok = (
                r.returncode == 0
                and _materialize_codex_work_log(r.stdout, wlog_out)
            )
        # mkstemp pre-creates the file, so "did haiku write?" is a size check,
        # not an existence check.
        has_body = wlog_out.exists() and wlog_out.stat().st_size > 0
        work_log_details = {"rc": r.returncode, "body_written": has_body}
        if is_codex:
            work_log_details["structured_output_ok"] = codex_output_ok
        log(sid, "work-log-done", **work_log_details)
        if has_body and r.returncode == 0 and codex_output_ok:
            skipped = wlog_out.read_text().strip().upper() in ("", "SKIP")
            if not skipped and not _claim_markdown(
                agent, sid, [(WORK_LOG_PATH.name, f"{today} {now} | {project}")]
            ):
                log(sid, "source-withdrawn")
                return 0
            appended = _append_work_log(wlog_out, project, today, now, sid, mode=cutoff_mode)
            if appended:
                _record_work_log_written(sid, transcript)
            work_log_ok = True
        elif r.returncode == 0 and not is_codex:
            # Haiku completed cleanly but skipped writing OUTPUT_PATH. Treat as implicit SKIP
            # so the session marks processed instead of looping in the retry queue forever.
            log(sid, "work-log-skip", reason="no-output-file")
            work_log_ok = True
        elif r.returncode == 0:
            log(sid, "work-log-invalid-output")
    except subprocess.TimeoutExpired:
        log(sid, "work-log-timeout")
    except sqlite3.Error as error:
        log(sid, "withdrawal-check-failed", error=str(error))
    finally:
        wlog_out.unlink(missing_ok=True)

    # Step c: agam-sync (sonnet) -> proposals JSON
    # Slice the transcript first. Big transcripts exceed sonnet's context and
    # burn the timeout budget on tool reads. Continuation runs preserve a
    # sliding window of pre-cutoff context alongside the delta so cross-turn
    # lesson linkage survives.
    sync_since_iso, _ = _compute_cutoff(sid, processed_path=PROCESSED, work_log_path=PROCESSED)
    sliced_path, window_n, delta_n = _slice_transcript_for_sonnet(transcript, sync_since_iso, sid)
    if sliced_path != transcript:
        try:
            orig_size = os.path.getsize(transcript)
            new_size = os.path.getsize(sliced_path)
            log(sid, "transcript-sliced",
                orig_mb=round(orig_size / 1024 / 1024, 2),
                sliced_mb=round(new_size / 1024 / 1024, 2),
                window_events=window_n,
                delta_events=delta_n,
                cutoff_mode=cutoff_mode)
        except OSError:
            pass

    # mkstemp for the same symlink-safety reason as the work-log temp above:
    # apply_proposals.py applies this file's content to identity files, so a
    # predictable path would be an attractive redirect target.
    _pfd, _pname = tempfile.mkstemp(prefix=f"proposals-{sid}-", suffix=".json")
    os.close(_pfd)
    proposals_path = pathlib.Path(_pname)
    sync_prompt = fill(
        PROMPTS / "agam-sync.txt",
        JSONL_PATH=sliced_path,
        AGAM_HOME=AGAM_HOME,
        WORK_LOG_PATH=WORK_LOG_PATH,
        SESSION_SIGNALS="AUTO",
        CONTEXT_SUMMARY="(watchdog: derive context from transcript)",
    )
    if is_codex:
        sync_prompt += (
            "\nDo not write files. Return JSON with every schema key. "
            "Use empty arrays for keys without proposals."
        )
    else:
        sync_prompt += JSON_SCHEMA_HINT.replace("{proposals_path}", str(proposals_path))
    sync_ok = False
    try:
        r = run_claude(
            sync_prompt,
            model="claude-sonnet-4-6",
            timeout=180,
            output_schema=PROPOSALS_OUTPUT_SCHEMA if is_codex else None,
        )
        codex_output_ok = True
        if is_codex:
            codex_output_ok = (
                r.returncode == 0
                and _materialize_codex_proposals(r.stdout, proposals_path)
            )
        proposals_written = (
            proposals_path.exists() and proposals_path.stat().st_size > 0
        )
        sync_details = {
            "rc": r.returncode,
            "proposals_written": proposals_written,
        }
        if is_codex:
            sync_details["structured_output_ok"] = codex_output_ok
        log(sid, "agam-sync-done", **sync_details)
        # Exit 0 with no proposals file is a clean "nothing to propose".
        sync_ok = r.returncode == 0 and codex_output_ok
    except subprocess.TimeoutExpired:
        log(sid, "agam-sync-timeout")

    # Clean up the sliced temp now that all sonnet calls are done.
    if sliced_path != transcript:
        try:
            pathlib.Path(sliced_path).unlink(missing_ok=True)
        except OSError:
            pass

    # Step d: apply (only if sonnet actually wrote proposals; mkstemp pre-creates
    # an empty file, so gate on size).
    apply_ok = False
    # True only when the applier ran and exited 0 on real proposals, as distinct
    # from apply_ok=True for "nothing to apply".
    proposals_applied = False
    try:
        if sync_ok and proposals_path.exists() and proposals_path.stat().st_size > 0:
            applier = TOOLS / "apply_proposals.py"
            r = subprocess.run(
                [str(applier), str(proposals_path)],
                timeout=30, capture_output=True, text=True,
                env=dict(os.environ, AGAM_SOURCE_AGENT=agent, AGAM_SOURCE_SESSION=sid),
            )
            apply_ok = r.returncode == 0
            proposals_applied = apply_ok
            log(sid, "apply-done", rc=r.returncode, stdout=r.stdout.strip(), stderr=r.stderr.strip())
        elif sync_ok:
            log(sid, "apply-skip", reason="no-proposals")
            apply_ok = True
    finally:
        proposals_path.unlink(missing_ok=True)

    # Step e: lint (fire and forget)
    lint = TOOLS / "agam_lint.py"
    if lint.exists():
        subprocess.Popen([str(lint), "--quick"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log(sid, "lint-fired")

    # Inventory discovery does not prove proposals were applied.
    # Applying is not idempotent: once proposals are applied, a retry would
    # duplicate them, so a failed work log alone (logged as work_log_ok=False)
    # does not make the attempt partial. With nothing applied, a retry is safe.
    if sync_ok and apply_ok and (work_log_ok or proposals_applied):
        log(sid, "done", graph_update_ok=graph_update_ok,
            work_log_ok=work_log_ok, sync_ok=sync_ok, apply_ok=apply_ok)
        return 0
    log(sid, "partial", graph_update_ok=graph_update_ok,
        work_log_ok=work_log_ok, sync_ok=sync_ok, apply_ok=apply_ok)
    return 1


if __name__ == "__main__":
    sys.exit(main())
