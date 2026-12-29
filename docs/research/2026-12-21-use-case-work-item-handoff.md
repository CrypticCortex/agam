# Weekly status from work-item handoffs

On 2026-12-21 a user asked an agent to prepare a short update for each open
work item. They needed two fixed writing styles and repeated the task weekly.

## Observed workload

The agent considered 42 sessions in one folder, about 300 MB of transcripts,
alongside the issue tracker and team chat. It read about 100 MB of transcript
text and paged through chat to produce under 5 KB of status updates.

Three details made the work expensive.

1. Every session used the same parent folder outside a Git repository.
   Directory and remote-based grouping could not distinguish the items.
2. Most work referenced a closed item. Two open successors owned that work.
   Earlier user notes supplied the mapping, which the agent reconstructed manually.
3. Three sessions on one day were forks with the same prompts. Counting each
   copy would have tripled the apparent evidence.

## What Agam supports now

[Work notes](../../README.md#handoffs-failed-attempts-and-decisions) store state,
next steps and open questions under a source and work key. Each note cites the
agent, session and event. A reader can ask for one item from a permitted project.

```bash
agam history context --agent codex --root ~/.agam-history --session review-2 --work PR-42
```

## Remaining gaps

The [roadmap](../../tasks.md#next-work) tracks user-confirmed aliases,
fork deduplication and evidence links from distilled graph facts. A shared
work key helps only once the agent knows which key to ask for.

The reporting tool still owns tracker and chat queries and the user's two
output styles. Agam supplies the permitted evidence for those reports.
