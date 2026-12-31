# Agam memory roadmap

Agam should help agents coordinate without asking the user to relay the same
context across sessions. Prioritize work that helps at least two clients and
can use evidence they already produce.

## Shipped

| Capability | Current scope | Limit |
|---|---|---|
| Conversation continuity | Opt-in capture and quoted recall through `agam history wire` | Source writers, readers and agent switches control visibility. Cursor delivery depends on its hooks. |
| Live activity | Claude and Codex report edited paths and advisory overlap warnings | Shell edits are outside the trace. Cursor gets an expiring rule file; its reload during a conversation is unconfirmed. Traces expire after two hours. |
| Work notes | Handoffs, decision topics, direct aliases, guarded revisions, alternatives and explicit failure resolutions | Revision guards are opt-in. Aliases need a terminal. |
| Recall | Revision-aware graph delivery, work-filtered possible answers, handoff pointers, context previews and nearby events | Bodies can still exceed a packet. Plain text matches are tentative. |
| Verified handoffs | `history resume` checks tracked files, JSON, TOML, YAML and Python symbols in the reader's checkout. `timeline` shows prior notes. | Only attached evidence can be checked. Test results are reported and expire on file drift. |
| Reviewable learning | `history suggest` extracts decisions, corrections, constraints, tasks and troubleshooting lessons. `promote` confirms a candidate. | Deterministic patterns and recent evidence. No automatic approval. |
| Preferences | Explicit session, repository, project, machine and global defaults | Local to one history root. Client instructions keep priority. |
| Graph dependencies | Aliases, code symbols, paths, task-specific ranking and `kg dependencies` | Only recorded relationships. Dependency reports are operator-only. |
| Memory trials | Paired task results, elapsed time, tokens and self-reported avoided work in CLI and optional dashboard | No automatic savings or causality claims. |
| Failed commands | Explicit notes warn before a matching Bash command; Claude's failed commands are listed | Codex failures are not observed. Observed failures never trigger advice. |
| Repository identity | Linked worktrees, and clones listed in `identity.json`, share one history | Activity traces stay per checkout. |
| Graph lifecycle | Provenance, source sessions, `agam kg retract`, `agam obsolete` and `agam supersede` | Facts from before source tracking are never closed by retraction. `kg impact` compares withdrawn facts to published copies and lists Markdown and unsupported edges for review. |
| Recall receipts | Delivered history events and graph entities, citations, explicit ratings and task outcomes | Graph name mentions are measured for Claude only. |
| Consolidation report | `agam kg consolidate` lists likely duplicates and unstated facts | Report only. |
| Scoped knowledge | Vault registry, sealed classification, review, publication and Codex recall | Claude and Cursor still use the shared graph. |
| Operations | Multi-agent install, launchd, systemd user timer, foreground watchdog and dashboard | Live client trust and profile selection require separate checks. |

See [setup and usage](README.md), [Codex publication](docs/architecture/codex-integration.md)
and the [vault implementation map](docs/plans/2026-07-19-user-defined-vaults.md).

## Next work

1. **Coverage of suggestions.** Measure precision on labelled, multi-turn sessions
   before adding more extraction patterns. Check repeated failures and unrelated fixes.
2. **Cursor delivery.** Test in a live client whether a changed workspace rule is read
   during a conversation.
3. **Recall quality.** Use paired trials on held-out work before allowing ratings
   or outcome counts to influence ranking. Keep the [replay checks](docs/memory-coordination.md#offline-release-checks)
   and the regression set in `tests/test_memory_regression.py` as release checks.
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
