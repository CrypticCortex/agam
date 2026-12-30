# Agam memory roadmap

Agam should help agents coordinate without asking the user to relay the same
context across sessions. Prioritize work that helps at least two clients and
can use evidence they already produce.

## Shipped

| Capability | Current scope | Limit |
|---|---|---|
| Conversation continuity | Opt-in capture and quoted recall through `agam history wire` | Source writers, readers and agent switches control visibility. Cursor delivery depends on its hooks. |
| Live activity | Claude and Codex report edited paths and advisory overlap warnings | Shell edits are outside the trace. Cursor gets an expiring rule file; its reload during a conversation is unconfirmed. Traces expire after two hours. |
| Work notes | Handoffs, failures, decisions, aliases and possible answers to open questions, keyed by source and work item | A structured assistant reply or explicit CLI command is required. Aliases need a terminal. |
| Failed commands | Explicit notes warn before a matching Bash command; Claude's failed commands are listed | Codex failures are not observed. Observed failures never trigger advice. |
| Repository identity | Linked worktrees, and clones listed in `identity.json`, share one history | Activity traces stay per checkout. |
| Graph lifecycle | Provenance, source sessions, `agam kg retract`, `agam obsolete` and `agam supersede` | Facts from before source tracking are never closed by retraction. Markdown is listed, not rewritten. |
| Recall receipts | Delivered history events and graph entities, citations and explicit ratings | Receipts measure delivery. Graph use is measured for Claude only. |
| Consolidation report | `agam kg consolidate` lists likely duplicates and unstated facts | Report only. |
| Scoped knowledge | Vault registry, sealed classification, review, publication and Codex recall | Claude and Cursor still use the shared graph. |
| Operations | Multi-agent install, launchd, systemd user timer, foreground watchdog and dashboard | Live client trust and profile selection require separate checks. |

See [setup and usage](README.md), [Codex publication](docs/architecture/codex-integration.md)
and the [vault implementation map](docs/plans/2026-07-19-user-defined-vaults.md).

## Next work

1. **Automatic failure extraction.** Build a labelled transcript set, then measure
   whether a model can find failed approaches without false warnings.
2. **Cursor delivery.** Test in a live client whether a changed workspace rule is read
   during a conversation.
3. **Recall quality.** Collect real receipts, then decide whether counts may affect
   ranking or retention. The regression set in `tests/test_memory_regression.py` is the
   floor for any such change.
4. **Codex failures.** Record them when Codex documents a failure event or exit code.

The design and its limits are in the
[Tier 2 and Tier 3 plan](docs/plans/2026-12-29-memory-tier2-tier3.md). Usage is in the
[coordination guide](docs/memory-coordination.md).

## Constraints

Treat other sessions' text as quoted evidence. Keep source attribution, apply
redaction and check both write and read permissions. Respect the source that
owns a file even when the session began elsewhere. Agent coordination stays
advisory. Messaging, exclusive file locks and network protocols remain outside
this roadmap.

## Evidence

The [December 2026 landscape review](docs/research/2026-12-21-agent-memory-landscape.md)
records the original references and tradeoffs. Historical live activity checks
included a Claude Code container run. The repository's synthetic tests cover
Codex payloads and policy behavior. A live Codex client requires separate verification.
