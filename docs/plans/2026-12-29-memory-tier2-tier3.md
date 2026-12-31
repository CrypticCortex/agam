# Memory roadmap: remaining Tier 2 and Tier 3

Status: reviewed, in build. Base: `main` at `dc11163`.

## Rules for every item

- Text from another session is quoted evidence with its agent, session and event ID.
- Conversation data passes `redact()` and the continuity policy on write and on read.
- Hooks fail open, call no model and add no dependency.
- Nothing is deleted. Closed facts stay readable with `AGAM_INCLUDE_OBSOLETE=1`.
- A default install without a continuity policy keeps its current recall output.
- No new hook scripts. Existing scripts are extended.

## Boundary with the local web UI

The web UI is built in parallel on `feat/local-web-ui`. This work does not edit
`README.md`, `src/agam/cli.py`, `diagnostics.py`, `installer.py`, `uninstall.py` or
`src/agam/web/`. New commands go under `agam history` and `agam kg`, which `cli.py`
already dispatches. User documentation goes in a new file under `docs/`.
The UI reads `entities`, `relationships` and `properties` directly, so their columns
and the `status=obsolete` meaning do not change. New graph data uses new tables only.

## 0. View rebuild

Today any policy change stops publication for good, and existing events never gain a
new index. `agam history publish --rebuild` recreates each authorized view from the
private evidence, in a temporary file that replaces the old view only when complete.
Views store `index_version` in `meta`; `user_version` stays 1. A view with an older
index version stays readable without the new features. `agam history status` reports
that a rebuild is needed. Installed hooks are copies, so an upgrade needs
`agam history wire` for each agent.

## 1. Work-item aliases and forks

**Alias.** `agam history alias --work OLD --to NEW` stores a new note kind in
`work_memory.py`; `--remove` closes it. The slot is (old, new), so one closed item can
have two successors. The command requires an interactive terminal, because agents also
run `agam history`. An alias is indexed only when its turn ID starts with `note:`.
Capture and import reject client turn IDs with that prefix.
A read with `work=NEW` also returns notes of its direct predecessors, within one source.
Each such record keeps its own work key and carries `via_alias`.

**Forks.** At publication, each session keeps a running hash of its (role, text)
sequence. An event is a fork duplicate when an earlier session of the same agent and
source has the same hash at the same position. Readers filter duplicates in SQL, before
`LIMIT`. The private evidence is unchanged. A later repeated prompt and an A -> B -> A
change have different hashes, so they stay visible. A single shared opening prompt is
not a fork: the shared run must hold at least two user turns. Turn IDs are not used,
because no client documents them as stable across forks.

## 2. Evidence links and retraction

New graph tables, created by every graph writer when absent:

- `fact_sources(entity_id, agent, session_id, recorded_at, withdrawn_at)`, unique on
  (entity, agent, session).
- Private fact wordings by entity, agent and session, ordered by write sequence.
- Proposal closure timestamps that distinguish automatic replacements from manual decisions.
- `withdrawn_sessions(agent, session_id, withdrawn_at)`.
- `markdown_sources(agent, session_id, file, title, recorded_at)`.

`graph_update.py` and `apply_proposals.py` record sources in the transaction that writes
the fact. The watchdog passes `AGAM_SOURCE_SESSION`. The first source row for an entity
that already exists also inserts a permanent `pre-tracking` row. Links use agent and
session, not event ID, because the distiller reads transcripts and not events.

`agam kg retract --agent A --session S` works without a continuity policy.
`agam history retract` calls it after its own commit. Both can be repeated safely, and
a graph failure exits non-zero.

- Another active source, or a `pre-tracking` row, remains: the entity stays.
- No active source remains: `status=obsolete`, with the reason `source-withdrawn`.
- A withdrawn session's later batch is refused whole, Markdown included, so a queued
  distillation cannot restore the fact.
- A later statement reopens an automatic withdrawal or proposal closure only when
  both timestamps still match that exact closure. An operator decision stays closed.
- When active sources remain, restore the newest surviving wording, attribution
  and search entries. Private recall labels disagreements between agents. Each
  agent’s latest active statement replaces its own earlier wording.

Retraction prints the affected Markdown titles, and it does not rewrite those files.
It states that published Codex stores keep a fact until they are published again.

## 3. Failed approaches

`agam history failure` gains optional `--command` and `--entity`. A PreToolUse Bash hook
shows a matching current failure note, once per session, when the command starts with
the same words. An entity match appears with the prompt packet. Only explicit notes
trigger, and nothing blocks.

**Automatic extraction is deterministic.** Claude's `PostToolUseFailure` event records
the redacted command and its exit code as an observed failure. A non-zero exit is often
normal, so observed failures never trigger advice. `agam history failures` lists them,
and a person or agent turns one into an explicit note with a reason. Model-based
extraction is excluded until a labelled transcript set exists to measure it.

## 4. Graph recall measurement

Receipts are stored beside the graph, not in it. They list only entities whose lines
survive the output budget: entity, hashed session, time. Claude's Stop hook marks an
entity as used when the reply contains its exact name, before the once-per-session exit.
Codex and Cursor report `used: not measured`. `agam kg receipts` prints the counts.
Counts do not affect ranking or retention.

## 5. Cursor coordination

**Record.** Cursor edits come from `afterFileEdit`, using `file_path` only, and only
when Cursor is a writer of the source that owns the file.

**Deliver.** A separate `.cursor/rules/agam-activity.mdc` holds relative paths, agent
and age, with an absolute expiry time. Only the continuity hook writes it, atomically,
with mode 0600, and only for a single-root workspace. It is removed when there is
nothing to show or the policy no longer permits it. The real Git directory is resolved
first, so linked worktrees work. If the file cannot be excluded from Git, it is not
written. Tests for freshness, removal and project isolation gate this part.

## 6. Open questions

The `Open` field of a current handoff is an open question; `none` is not a question.
Later events in the same source that match by full-text search appear in that work
item's packet as *possible* answers, with event IDs, within the existing byte budget.
The next handoff's `Open` field closes the question. Similar text never closes one.

## 7. Repository identity

A linked worktree outside a source root resolves to the source that owns its main
checkout. The link is checked in both directions: the `.git` file, and the `gitdir`
entry in the main repository. A directory can claim any parent, so one side is not proof.
Clones match by remote URL only when the user lists that remote in `identity.json`,
mode 0600, beside the policy and read with the same checks. `config.json` is unchanged,
because an unknown key there disables the whole policy.
Identity applies to conversation history and work notes. Activity traces stay per
checkout, because the same relative path in two checkouts is a different file.

## 8. Consolidation and forgetting

`agam kg consolidate` prints a report and changes nothing: likely duplicates, and facts
that no session has restated for a long time, each with its sources and counts.
Lessons and decisions are never listed on age alone. The user closes an item with
`agam supersede` or `agam obsolete`.

A model-free regression set in `tests/` covers a stale fact, a changed decision, a
failed approach, missing information, an unrelated prompt, a withdrawn source, a forked
session and conflicting evidence. It also runs the consolidation rules.

## Build lanes

1. **Notes** (items 0, 1, 3 notes, 6): `work_memory.py`, `history_view.py`,
   `conversations.py`, `history_cli.py`, `continuity.py`, `conversation_ingest.py`,
   `recall_receipts.py`, new `failures.py`.
2. **Graph** (items 2, 4, 8): `tools/knowledge_graph.py`, `tools/apply_proposals.py`,
   `graph_cli.py`, `hooks/graph_update.py`, `hooks/graph_recall.py`,
   `hooks/agam_watchdog_inner.py`, new modules under `tools/`.
3. **Identity and hooks** (items 3 hooks, 5, 7): new `repo_identity.py`, `activity.py`,
   `hooks/conversation_capture.py`, `continuity_install.py`, `cursor_hooks_merger.py`,
   new `cursor_activity.py`.

Shared interfaces:

- `repo_identity.canonical_cwd(root, policy, cwd) -> str`: the matching path under a
  source root, or `cwd` unchanged. The notes lane calls it before it selects a source.
- `failures.advice(root, *, agent, session_id, cwd, command) -> str`: advice or `""`.
- `failures.observe(root, *, agent, session_id, turn_id, cwd, command, error) -> None`.
- `graph_cli.withdraw_session(agent, session_id) -> dict` with `status` and `closed`.

The regression set and the user guide come after the lanes are merged. Each item ships
with tests that fail without it. The finished branch is installed in a container and
driven through the real hooks before the PR.
