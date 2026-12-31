# Coordinating agents through memory

This guide covers work-item aliases, failed-command advice, retraction, linked
worktrees, Cursor activity and the graph reports. Set up
[conversation history](../README.md#conversation-continuity-and-live-activity-opt-in)
first. The graph commands also work without it.

This guide is newer than two statements in the README: retraction now also closes
graph facts, and Cursor edits are now recorded.

## Upgrade an existing history

Installed hooks are copies, so wire each agent again. Then rebuild the views.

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

Add `--remove` to undo it. PR-42 then also shows the notes of PR-41, each marked with
`via_alias`. An alias covers one step and one source.

**Open questions.** Later messages that match a handoff's `--open` text appear as
`possible_answer_to`. They are search matches, so check them. The next handoff closes
the question.

**Forks.** Turns copied into a forked session appear once, if the two sessions share at
least two user prompts from the start.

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

## Graph reports

```bash
agam kg receipts
agam kg consolidate --days 180
```

`receipts` counts the entities that recall delivered. Only Claude has a `used` count,
which means the reply contained the exact name. The counts do not change recall.

`consolidate` lists likely duplicates and facts that no session has restated. It changes
nothing. Close an item with `agam supersede OLD NEW` or `agam obsolete NAME`.
