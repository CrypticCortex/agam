# Agam memory roadmap

Agam should help agents coordinate without asking the user to relay the same
context across sessions. Prioritize work that helps at least two clients and
can use evidence they already produce.

## Shipped

| Capability | Current scope | Limit |
|---|---|---|
| Conversation continuity | Opt-in capture and quoted recall through `agam history wire` | Source writers, readers and agent switches control visibility. Cursor delivery depends on its hooks. |
| Live activity | Claude and Codex report edited paths and advisory overlap warnings | Shell edits and Cursor are outside the trace. Traces expire after two hours. |
| Work notes | Handoffs, failures and decisions keyed by source and work item | A structured assistant reply or explicit CLI command is required. |
| Graph lifecycle | Provenance, lessons, `agam obsolete` and `agam supersede` | Retraction of a history session leaves independently stored graph facts intact. |
| Recall receipts | Complete delivered history events, citations and explicit ratings | Receipts measure delivery. Correctness needs separate evaluation. |
| Scoped knowledge | Vault registry, sealed classification, review, publication and Codex recall | Claude and Cursor still use the shared graph. |
| Operations | Multi-agent install, launchd, systemd user timer, foreground watchdog and dashboard | Live client trust and profile selection require separate checks. |

See [setup and usage](README.md), [Codex publication](docs/architecture/codex-integration.md)
and the [vault implementation map](docs/plans/2026-07-19-user-defined-vaults.md).

## Next work

1. **Work-item aliases and forks.** Let users map a closed item to its successors.
   Deduplicate repeated prompts from forks while preserving deliberate reversions.
   The [weekly status case](docs/research/2026-12-21-use-case-work-item-handoff.md)
   shows why a project path alone loses detail.
2. **Evidence links and retraction.** Associate distilled graph facts with source
   sessions and event IDs. Define what to do when one of several sources is
   withdrawn, including how a later publication should treat that fact.
3. **Failed approaches.** Connect confirmed failures to commands or entities.
   Keep speculative explanations out of the trigger path. Validate automatic
   extraction separately from the existing explicit failure notes.
4. **Graph recall measurement.** Count complete injected entities and evaluate
   stale facts, changed decisions and cases where recall should abstain. Measure
   quality before using these counts for ranking or retention.
5. **Cursor coordination.** Evaluate the workspace rule as a delivery channel
   for permitted activity. Test freshness, removal after policy changes and
   isolation between projects before adding any shared traces.

## Later experiments

- Link worktrees and clones by repository identity while keeping work keys for
  sessions outside repositories.
- Match unresolved questions with later, cited answers.
- Evaluate consolidation and forgetting policies against a regression set
  with conflicting evidence, failed approaches and missing information.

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
