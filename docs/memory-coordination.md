# Coordinating agents through memory

This guide covers work-item aliases, failed-command advice, retraction, linked
worktrees, Cursor activity and the graph reports. Set up
[conversation history](../README.md#conversation-continuity-and-live-activity-opt-in)
first. The graph commands also work without it.

## Upgrade an existing history

After [refreshing the standard installation](../README.md#configuration-and-updates),
wire each agent that uses optional history again. Installed hooks are copies.
Rebuild the authorized views once to pick up work index version 3. This replays
existing evidence locally. It does not enable collection for another client.

```bash
agam history wire --agent claude --root ~/.agam-history
agam history wire --agent codex --root ~/.agam-history
agam history publish --rebuild --agent claude --root ~/.agam-history
```

Restart each client, and review the new Codex hooks in `/hooks`.
Run `publish --rebuild` again after each change to `config.json`. Until then,
readers get nothing. `agam history status` shows `rebuild_needed`.

## Work items

**Named items.** When a prompt names a known key such as `PR-42`, the agent receives
that item's handoff and notes. A key made only of letters needs `--work`, because it
can be an ordinary word.

**Aliases.** Join a closed item to the item that continues it. A person must run this
in a terminal.

```bash
agam history alias --work PR-41 --to PR-42 --agent claude --root ~/.agam-history
```

PR-42 now also shows the notes of PR-41, each marked with `via_alias`. An alias
covers one step and one source. Add `--remove` to undo it.

**Open questions.** Agam selects up to three later matches for the named
handoff's `--open` text. It filters structured work keys and obvious conflicting
ticket numbers such as PR-99 before ranking. Direct predecessors qualify.
Ordinary messages without a key can still match. A label of `possible_answer_to`
points back to the question. `answer_match` distinguishes a decision from a
text hit. Check both. Only a new handoff can close the question.

**Forks.** Turns copied into a forked session appear once, if the two sessions share at
least two user prompts from the start.

## Review a handoff

Run these commands inside the configured source. Use the reader's real session
to exclude that session's own events. Replace `EVENT_ID` with a returned ID.

```bash
agam history context "Resume PR-42" --explain --session review-2 --agent codex --root ~/.agam-history
agam history search --event-id EVENT_ID --around 2 --agent codex --root ~/.agam-history
agam history search "launch date" --match all --agent codex --root ~/.agam-history
```

The preview lists event IDs, selection reasons, bytes and delivery as `body`,
`pointer` or `omitted`. It neither includes bodies nor records delivery. The hook
budget is 6,144 UTF-8 bytes. A normal standalone context call allows 8,192.
Recent messages keep priority. A named handoff can shrink to its work key,
event ID and an omission marker. Only whole bodies earn receipts.

`--around` returns up to 1–10 current neighbors on each side, limited to the same
source, agent and session. A hidden, withdrawn or copied anchor returns nothing.
Omit `--around` to fetch a single event. Search normally accepts any term.
`--match all` requires every term, with a limit of 16 terms.

## Revise a decision

```bash
agam history decision "Use SQLite" --work PR-42 --topic storage \
  --agent claude --session build-1 --root ~/.agam-history
agam history decision "Keep SQLite in WAL mode" --work PR-42 --topic storage \
  --based-on EVENT_ID --agent codex --session review-2 --root ~/.agam-history
agam history alternatives --work PR-42 --agent codex --root ~/.agam-history
```

The topic is a short key like `storage` or `testing`. The default topic stays
independent. Use `--based-on` on a decision, handoff or failure to check the
revision you read. This requires read and write access. Agam checks the private
log inside the write transaction even if publication lags. A stale update returns
`conflict` and a nonzero exit code. Review the alternative, read the current note
and submit the chosen wording against its current ID. Unguarded edits retain the
existing replacement behavior.

Imports preserve order within a new transcript. A conflicting import for a slot
that already had a current note is held for review. Neither kind of alternative
is injected into a session.

## Check a file behind a claim

```bash
agam history decision "Serialize writes" --work PR-42 --topic locking --path src/app.py \
  --agent claude --session build-1 --root ~/.agam-history
agam history check --event-id EVENT_ID --agent codex --root ~/.agam-history
```

Use `--path` on an explicit decision or failure for a tracked, authorized Git file
relative to the current directory. The note stores a path, commit and fingerprint.
A check reads up to 4 MiB in the reader's checkout, including uncommitted edits.
Look for `checked_at` and `unchanged`, `changed`, `missing`, `moved` or `unknown`.
An exact staged or committed rename can return `moved_to` and a separate
`content` result. A changed commit alone does not invalidate the claim.
Verify the behavior before relying on it.

Claude and Codex can show one matching note before an edit. The hook examines up
to six target paths, 32 matching records and two files of at most 256 KiB each.
It runs no Git command or tests. It can repeat a hint when the state changes
in that checkout. Larger files, long notes and shell edits need an explicit check.

## Failed commands

```bash
agam history failure "Parallel migration" --reason "SQLite writer lock" \
  --command "make migrate" --entity billing-db --work PR-42 \
  --agent claude --root ~/.agam-history --session build-1
agam history failures --agent claude --root ~/.agam-history
```

Before a Bash command that starts with `make migrate`, the agent sees the note, once
per session. The command still runs. A prompt that names `billing-db` also gets it.

Claude's failed Bash commands are recorded with their exit code, without their output.
`agam history failures` lists them. They never create advice, because a non-zero exit
is often normal. Codex documents no failure event, so its failures are not recorded.

Resolve a specific current failure once you have verified the fix.

```bash
agam history resolve --event-id FAILURE_ID --reason "Serial migration passed on a clean database" \
  --agent codex --session review-2 --root ~/.agam-history
```

A resolution links to one failure and leaves similar commands alone. This requires
read and write access to its source. A new failure can warn again. Retracting
the resolution restores the warning only if the failure remains eligible. A
successful command alone never resolves a warning.

## Retract a session

```bash
agam history retract --session build-1 --agent claude --root ~/.agam-history
agam kg retract --session build-1 --agent claude
```

The first command withdraws the conversation and the graph facts. The second one works
without a history policy. Both can be repeated.

A fact closes only when no other session supports it. Facts from before this feature,
manual entries and imports are never closed. Text in `AGAM.md` and `THISAI.md` is listed
for you to review, and is not changed. Published Codex stores keep a fact until you
publish again. A fork is a separate session, so retract it separately.

The private graph keeps each session’s latest wording from the time this
version is installed. A change by the same agent replaces its earlier statement
in recall. If different agents disagree under one name, private graph recall
quotes their latest accounts separately. Retracting the latest statement restores
the previous active wording and updates search. Agam cannot recover wording
overwritten before the upgrade. Session IDs and alternate statements stay out of
published stores.

An agent can restate a fact that an automated proposal closed. An explicit
operator decision to retire or supersede the fact still takes precedence.

### Inspect downstream copies

```bash
agam kg impact --agent claude --session build-1
```

This operator report reads the current publication and compares the affected
facts by ID, name and projected fields. Check the withdrawal effect separately
from the copy status. A restored fact can still have stale wording in a vault.
A verified copy may match, be stale or lack the fact. Missing evidence or an
unverifiable store yields `unknown`. No active publication yields `unpublished`.
The report uses the existing versioned manifest and preserves sealed stores.
Review the listed Markdown entries manually. Revision checks cover whole files
tracked since this upgrade. Older entries may lack a fingerprint.

Relationships first observed under source tracking keep their own support.
If all support is withdrawn, the operator can review the edge. Default graph
recall and a fresh publication omit it. Manual and earlier untracked edges
survive. After publishing, run the report again. A previously delivered packet
cannot be recalled from a client.

## Worktrees and clones

A linked worktree outside the source root uses the history of its main checkout, with
no setup. To include a separate clone, list its `origin` in
`~/.agam-history/identity.json`, mode `0600`:

```json
{
  "version": 1,
  "remotes": {"https://github.com/you/app": "/absolute/path/to/app"}
}
```

List only remotes that you trust. Any clone with that `origin` can then read and write
the history of that source. Submodules and `--separate-git-dir` checkouts are not matched.

## Cursor activity

Add Cursor to the policy, then wire it. Its edits are then recorded by path. Other
agents' recent edits appear in `.cursor/rules/agam-activity.mdc`, which expires within
two hours. Agam excludes this file from Git, and does not write it if it cannot.
Whether Cursor reads a changed rule during an open conversation is not confirmed.

## Read the counts

Use [history metrics and feedback](../README.md#measuring-recall) inside the
source. Feedback applies to the latest matching receipt in the given reader
session. Ratings accept `helpful`, `wrong`, `outdated`, `irrelevant`, `misleading`,
`used` or `ignored`. An optional, redacted `--reason` fits one line of up to 1,024
bytes. `history outcome` records `passed`, `failed` or `unknown` independently.

`cited` counts detected event IDs. An unrated citation stays unrated. Prefer
`explicit_used` for a person's `used` rating. The compatibility count `used`
also includes citations, helpful ratings and old use signals. `legacy` counts
earlier ambiguous records. Missing task results stay unknown. The event and
reason lists require current visibility. No count changes ranking or retention.

## Graph reports

```bash
agam kg receipts
agam kg consolidate --days 180
```

The 2,048-byte graph recall packet can omit statements. The hook only suppresses
previously delivered statements with the same visible revision and scope.
A skipped statement stays eligible on a later instruction. Corrections and
restored wording can return. A name in the header alone earns no receipt.

`receipts` counts the entities that recall delivered. Only Claude has a `used` count,
which means the reply contained the exact name. The counts do not change recall.

`consolidate` lists likely duplicates and facts that no session has restated. It changes
nothing. Close an item with `agam supersede OLD NEW` or `agam obsolete NAME`.

## Offline release checks

```bash
uv run pytest -qs tests/test_recall_benchmark.py
uv run pytest -q tests/test_graph_receipts.py tests/test_history_recall.py tests/test_memory_regression.py
```

The [original experiment](research/2026-12-31-agent-memory-gaps.md#what-happened-in-agam)
ran against `bebef4e`. The permanent replay checks 17 message sizes, both
Claude and Codex directions, and four correction placements. It prints bytes and
median and 95th percentile builder times. These are synthetic delivery checks.
They cannot tell whether a live model used the evidence correctly.

| Observation | Baseline | Updated |
|---|---:|---:|
| Previously omitted graph statements recovered on a later instruction | 0/13 | 13/13 |
| Complete handoff with unrelated intervening turns | 23/34 | 30/34 |
| Complete handoff and matching answer together | 16/34 | 22/34 |
| Correction in the latest reply | 28/34 | 28/34 |
| Correction in the preceding user message, with or without a work key | 14/34 each | 14/34 each |

All 34 unrelated-turn packets retained at least a handoff pointer. The remaining
four lacked its body. Large corrections can still exceed the budget.
