# Use case from real work: handoff keyed by work item

Source: one user's real multi-session work, observed on 2026-12-21.
Written by another Claude Code session as input for ranking `tasks.md`.
Not a task decision. Rank it yourself.

## What the user did

The user asked one agent to write status updates for open work items.
It took 3 sources:

- 42 past agent sessions in one folder (about 300 MB of transcripts).
- The issue tracker.
- Team chat.

The output was a short status line per work item, in two fixed styles.
The user does this every week.

## What went wrong

1. **The key is the work item, not the folder or the repo.**
   - All sessions ran in one parent folder that is not a git repo.
   - So keying by cwd or by git remote (tasks.md item 8) groups everything into one bucket.
2. **Sessions cite the wrong item.**
   - Most work was filed under an item that was already closed.
   - Two other open items owned that work.
   - The agent had to map closed item -> open items by hand. The user's own earlier notes held that mapping.
3. **Forked sessions repeat content.**
   - 3 sessions from one day were forks with the same prompts.
   - A naive count triples the evidence.
4. **Cost.**
   - The agent read about 100 MB of transcript text and paged chat search to rebuild state.
   - The useful result was under 5 KB.

## How it maps to tasks.md

- **Item 11 (structured handoff):** the need is the same (state / next step / open loops). But it is per work item, not per source.
- **Item 4 (evidence links):** each status line needs a session id plus a link, so a reader can check it.
- **Item 8 (repo identity):** this case shows that repo identity alone is not enough. A user-confirmed alias map (closed item -> open items) is needed.

## Not an Agam concern

- Pulling from the issue tracker and team chat.
- Rendering the user's fixed status styles.

These stay in a separate work tool. Agam can be the store that tool reads.
