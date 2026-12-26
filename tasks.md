# Agam memory tasks

Goal: coding agents that coordinate through Agam without the user relaying
context between them.

Evidence: [docs/research/2026-12-21-agent-memory-landscape.md](docs/research/2026-12-21-agent-memory-landscape.md)
(industry systems, multi-agent prior art, forum pain points, all links opened).

## How this list is ranked

Agam's unique position: hooks already see every prompt, edit and session end in
Claude Code, Codex and Cursor. Competitors (agent-coord, mcp_agent_mail,
shared-agent-memory, agent-work-mem) depend on agents *choosing* to announce,
claim or hand off, and they all admit agents forget. So Agam should coordinate
from traces agents leave anyway (stigmergy), not from new tools agents must
remember to call.

Rank = (value for collaborating agents) x (uniqueness) / (cost), with two gates:

- **Reach:** works for at least two of Claude, Codex, Cursor. Each item names its Cursor fallback.
- **Trust:** anything that moves one session's text into another agent's prompt
  must carry source agent + session, pass `conversations.redact`, respect the
  continuity vault policy (sources / profiles / readers), and be framed as quoted
  evidence. This is the poisoning path the forums warn about, so it is part of
  each item, not a later task.

Hook reach today (from the code on `main`):

- Claude: SessionStart, UserPromptSubmit, PreToolUse (Bash, Edit|Write), PostToolUse (Bash), Stop.
- Codex: SessionStart, UserPromptSubmit, PreToolUse (`*`), Stop. Edits arrive as `apply_patch` with `*** Update File:` headers.
- Cursor: the always-on rule file is the one reliable channel. `cursor_stop.py` records that `sessionStart` and `postToolUse` injection are dropped by Cursor.

Already shipped, so not on this list: cross-session conversation continuity for
all three agents (PR #12). It covers most of "automatic handoff": the next
session in a source sees the last turns of the previous one. A structured
handoff (state / next step / open loops) is item 7. Also shipped: soft `obsolete`, per-entity `source-agent`,
command/file/error-triggered lessons, classifier review queue.

## Tier 1: build now (this PR)

1. **Live activity traces (stigmergy board).** [DONE in this PR]
   - What: edit hooks record which files each live session touches. Other
     sessions in the same continuity source get a short "who is touching what"
     packet on session start and on a prompt, only when it changed since they
     last saw it.
   - Overlap warning: a PreToolUse edit (Claude and Codex) on a file that
     another session edited more recently than this one gets a one-line
     advisory note. The trace itself is written on PostToolUse, after the edit
     ran. It never blocks.
   - Difference from prior art: agent-coord also tracks edits passively through
     a PreToolUse hook, so passive tracking alone is not new. Agam's version
     spans Claude and Codex with no daemon, is bound to the vault policy, and
     each trace carries the continuity `session_id`, so a reader can look up
     what that session was asked (`agam history`).
   - Why first: no LLM, deterministic, testable in a container.
   - Trust: each trace is keyed by the source that owns the *file path* (not
     the session cwd), and only if the agent is a writer of that source; paths
     under no source are dropped. Readers see only their profile's view. Only
     relative paths are stored, no file content. Paths are emitted JSON-quoted
     under an evidence header with a byte cap. Traces expire by TTL.
   - Gate: active only where the user ran `agam history wire` (opt-in
     continuity policy). A default install is unchanged.
   - Limits: edits made through shell commands (`sed`, heredocs, formatters)
     leave no trace. Existing continuity users must re-run
     `agam history wire` and restart the agent (Codex may need `/hooks` trust).
   - Cursor fallback: none in this slice. Cursor hook injection is unreliable
     (`cursor_stop.py`); the rule-file digest is the follow-up channel.
   - Payload shapes: checked against the official hook docs
     (https://learn.chatgpt.com/docs/hooks, https://code.claude.com/docs/en/hooks)
     and run through the installed hooks in a container. A live Claude Code
     2.1.353 run in a container recorded a real Write and a second real session
     reported it. No live Codex binary run (no Codex credentials in the container).

## Tier 2 implementation status

- Structured failures, handoffs and decisions are indexed from full assistant
  summaries or `agam history` commands. There is no model inference from free text.
- `agam supersede` closes old graph entries. `agam kg` exposes the operator tool.
- Session retraction covers conversation events and their work notes. Linking
  separately distilled graph facts to those events remains open.
- Receipt counts cover complete conversation events. Automatic citations and
  explicit ratings are supported. Graph-level instrumentation, automatic pruning,
  work aliases and fork detection remain future work.

## Tier 2 design notes

2. **Negative knowledge ("tried X, failed because Y").** The distiller extracts
   failed approaches and attaches them to an entity or command; lesson triggers
   surface them before another agent repeats them. Needs an LLM pass, so it
   needs a live test with credentials. Claude PostToolUse can also record failed
   commands deterministically once the failure signal is verified.
3. **Close, don't delete (temporal supersession).** `valid-from`,
   `superseded-by`, `superseded-at` on entities; a new decision on the same
   entity closes the old one instead of piling up contradictions. Extends the
   existing `obsolete` property.
4. **Evidence links + cascade retract.** Every distilled item records the
   session id and continuity `event_id` it came from; `agam retract <session>`
   closes everything derived from a bad session (self-poisoning fix).
5. **Recall receipts + used/ignored counters.** Log what each prompt injected;
   count when an injected entity is later cited or edited; rank and prune by it.
6. **Agent write path mid-session.** The operator CLI now exposes `agam kg`
   and the Claude template points to the shared data home.
7. **Structured handoff keyed by work item.** Distilled state / next step /
   open loops per *work item*, on top of continuity, each line citing its
   session id and `event_id` (item 4). Needs a user-confirmed alias map
   (closed item -> open items) and fork dedup (forked sessions repeat the same
   prompts). Evidence: [use-case note](docs/research/2026-12-21-use-case-work-item-handoff.md),
   a weekly status task that read ~100 MB of transcripts for a <5 KB result.
   Moved up from Tier 3 because it is observed real use, not a guess.

## Tier 3: later

8. **Open-question queue.** Unresolved questions from one session are matched
   (FTS) against later sessions' distillations and the answer is routed back.
9. **Repo identity by git remote**, not absolute path, so worktrees and clones
   share memory. Not enough alone: the use-case note shows work in a non-git
   parent folder, where the work item (item 7) is the real key.
10. **Decay / forgetting policy** driven by item 5's counters.
11. **Periodic consolidation pass** with cited evidence (reflection, Letta-style
    sleep-time).
12. **Memory eval harness**: knowledge-update and abstention cases modelled on
    LongMemEval, plus coding-specific cases.

## Rejected

- Building agent-to-agent messaging or file locks: Claude Code has
  cross-session messaging, and agent-coord / mcp_agent_mail already do locks.
  Interoperate instead.
- Same-file locking as a headline feature: commodity. Agam's overlap warning is
  advisory and passive only.
- A2A protocol: built for networked agents across vendors, hides memory on
  purpose; wrong fit for one machine.

## Vocabulary

See section 4 of the research file (`/reframe`): stigmergy, blackboard,
lease, bi-temporal validity, provenance, context poisoning, context rot,
procedural memory, ready work.
