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

## Resume another agent's work

Inside the authorized project, create a handoff and inspect it in the receiving
checkout. Replace paths and session IDs with your own. A reported result refers
to the files the writer attached at capture time.

```bash
agam history handoff --work PR-42 --agent claude --root ~/.agam-history --session build-1 \
  --objective "Move storage" --state "Adapter implemented" --next "Check rollback" \
  --open "Which launch date?" --path src/app.py --path tests/test_app.py \
  --selector python:Storage.connect --expected present --test-result passed
agam history resume --work PR-42 --agent codex --root ~/.agam-history --session review-2
agam history timeline --work PR-42 --agent codex --root ~/.agam-history
```

Without `--work`, `resume` selects a single current handoff or returns up to
12 keys to choose from. A brief includes up to six current decisions, four failed
attempts and three possible answers. It checks at most three attached notes,
starting with the handoff. It creates no receipts. The remaining evidence is
available with `check --event-id`. Read all reported progress as quoted history.

Use one to four explicit `--path` arguments. Alternatively, `--recent-edits`
uses this writer session's edit traces from the past two hours. It requires one
to four distinct tracked files under the current directory. Cross-checkout
activity, shell edits and other sessions cannot add paths to that list. Review
the list before preserving it in history. Use explicit paths for a linked
worktree outside the source or for a selector.

The timeline shows recorded order in this source and exact work key, including
older decisions, failures and resolutions. `current` indicates the present
slot holder. Only current access permits a historical read. Withdrawn events,
replaced message bodies, copied forks and unapproved alternatives are excluded.
Use `--limit 25` (maximum 100) and `--before SEQ` for older pages.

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
text hit. A `reply` can also be a short date, time or yes/no response in the
immediately following user turn of the same writer session. A standalone
“Friday” in another session cannot qualify through adjacency. A question ending
in a question mark is excluded. These are tentative matches. Only a new
handoff can close the question.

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

The preview names the inferred intent. Debugging prioritizes failure notes,
rationale and change prompts prioritize decisions, and a request to resume or
find pending work retains handoffs and open questions. Recent user evidence
keeps priority. The preview lists IDs, selection reasons, bytes and delivery as `body`,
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

### Verify a specific claim

```bash
agam history decision "Use PostgreSQL" --work PR-42 --topic storage --agent claude \
  --root ~/.agam-history --session build-1 --path compose.yaml \
  --selector yaml:/services/db/image --expected postgres:16
```

| Selector | Evidence checked |
|---|---|
| `json:/packages/node_modules~1pkg/version` | A scalar in a JSON lockfile |
| `toml:/project/name` | A TOML value |
| `yaml:/services/db/image` | A plain YAML value, with PyYAML available |
| `python:Storage.connect` | A declared Python symbol, using the syntax tree |

Structured selectors use JSON Pointer escaping. A slash in a key becomes `~1`.
The selector applies to the first file. Omit `--expected` to capture the current
value or presence. Supply plain text for a scalar or `present` / `absent` for a
symbol. The stored expectation is a hash. Paths and selectors are visible to
readers, so keep secrets out of them and command arguments.

The result separates file state from `claim`. A comment can change the file
while the claim stays `verified`. A changed property can be `contradicted`.
Missing files, unsafe input or an unavailable parser can yield `unknown`.
Automatic checks read at most 256 KiB per file. Parsing is limited to 64 KiB
for YAML and Python and 1 MiB for JSON and TOML. YAML anchors, tags and
duplicate keys are unsupported. No project code is executed.

`--test-result passed` or `failed` is a writer's report. A change in any attached
file makes the current reported result `unknown`. Even identical files cannot
establish that dependencies, environment or tests still match.

## Review suggested memories

```bash
agam history suggest --agent codex --root ~/.agam-history --work PR-42
agam history promote --candidate-id CANDIDATE_ID --confirm --work PR-42 \
  --agent codex --root ~/.agam-history --session review-2
```

Agam derives suggestions on demand from the latest 50 visible turns and
bounded tool observations. It recognizes short, explicit statements such as
“Correction: PR-42 uses WAL”, “Never run migrations in parallel”, “We decided
to keep SQLite” and “Next: test rollback”. It also links eligible resolutions
or same-session retries to the original failed attempt. These patterns can
miss long discussions, implied choices and unlabeled work.

Inspect the text, work key and source event IDs. Supply a work key on promotion
when none was detected. Confirmation rechecks the authorized snapshot and
writes a separate decision topic or an unoccupied handoff. It cannot replace
an existing handoff. Withdrawing or revising the cited event retires the
confirmed quotation from recall and the timeline. A lesson never reopens a
resolved command warning. Unconfirmed suggestions stay out of active notes.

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
is often normal. Codex failures are outside this capture path.

Advice recognizes simple wrappers such as `rtk`, `rtk proxy`, `env`, `command`
and `timeout`. It avoids evaluating compound shell expressions. A Claude Bash
post-tool event can establish a successful retry only with an explicit integer
zero in `tool_response.exit_code`, a matching recent failure and unambiguous
arguments in the same session. If the client omits that field, Agam records
no success. It never stores command output or assumes a fix caused success.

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

## Set scoped preferences

```bash
agam history prefer "Use concise replies" --key style --scope project \
  --agent claude --root ~/.agam-history
agam history prefer "Explain every step" --key style --scope session \
  --session review-2 --agent codex --root ~/.agam-history
agam history preferences --session review-2 --agent codex --root ~/.agam-history
agam history prefer --key style --scope session --remove \
  --session review-2 --agent codex --root ~/.agam-history
```

A narrower setting with the same key wins. The order from most specific to
broadest is session, repository, project, machine and global. Removing the
session setting exposes the project default again. The effective list names
overridden scopes. A session key includes its agent and source. Repository
scope follows the canonical Git checkout, project scope follows the configured
source, and machine scope follows the local hostname. Global means all eligible
projects in this history root. Only machine and global writes require a terminal.

Use an authorized operator shell. Writing requires capture, recall and source
writer access. Each scope stores up to 32 explicit settings of 512 bytes each
in private files under `preferences/`. Settings are independent of session
transcripts. Remove them explicitly. No chat, suggested memory or client file
automatically becomes a setting. Clients receive quoted preferences within a
1,024-byte share of the history budget. Higher-priority client rules still apply.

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

## Measure task outcomes

Use a fresh task key per matched pair, with isolated agent sessions and the
same test, model, checkout and tool budget. Run once with recall disabled
and once with it enabled. Record each outcome from the same authorized
reporting profile after the runs. The commands below use **illustrative data**.
The condition labels describe your experiment. They do not switch recall on or off.

```bash
agam history outcome failed --task trial-1 --condition baseline --session off-1 \
  --tokens 8200 --elapsed-ms 46000 --agent codex --root ~/.agam-history
agam history outcome passed --task trial-1 --condition memory --session on-1 \
  --tokens 6100 --elapsed-ms 39000 --handoff --avoided-retries 1 --avoided-repeats 1 \
  --agent codex --root ~/.agam-history
agam history dashboard --agent codex --root ~/.agam-history
```

The two conditions are paired within a reader, project and policy. Repeating an
identical observation is safe. A conflicting submission leaves the original
unchanged. Use a new task key to rerun a pair. Task and session IDs are hashed.
Outcomes with `unknown` results stay out of pass comparisons. The report includes
wins and regressions. Time and token changes are memory minus baseline summed
over pairs with both values. Negative values indicate lower usage. Missing
measurements remain unknown. Avoided retries, repeated explanations and
successful handoffs are self-reports, separate from measured changes. An
`outdated` rating is feedback from a reader.

To display these aggregates on the local web Home page, set all three variables
when installing or refreshing the UI service. The example assumes the current
directory belongs to the project being measured.

```bash
export AGAM_HISTORY_ROOT="$HOME/.agam-history"
export AGAM_HISTORY_CWD="$PWD"
export AGAM_HISTORY_AGENT=codex
```

Then run the normal `agam init` setup for the clients you use. The generated
systemd or launchd service keeps these values. To disable the panel, unset all
three and refresh setup. The browser cannot select another directory or reader.
No trial data is shown by default. Opening `agam ui` alone does not update an
already installed service.

### Reproduce the synthetic paired evaluations

[Comparison report and scoring rules](research/paired-memory-evaluation.md)

From the repository root, use a new directory for each experiment. This creates a
synthetic history policy, separate from your normal history. It never needs a
signed-in agent. Use a checkout with Git and an already synced environment.

```bash
RUN=$(mktemp -d)
.venv/bin/python -m agam.evaluation --output "$RUN/fixture" --repeats 5
.venv/bin/agam history dashboard --agent codex --root "$RUN/fixture" --cwd "$RUN/fixture/atlas"
```

For a **local model run**, use a Python environment with Agam and
`llama-cpp-python` already installed, and an existing GGUF chat model with a
compatible chat template. Check available memory before loading it. No provider
credentials are needed. A missing file or runtime stops the run.

```bash
.venv/bin/python -m agam.evaluation --output "$RUN/model" --repeats 10 --model /absolute/path/to/chat.gguf
```

Each run writes `comparison.json` with one observation per arm, the ordered probe
outcomes and matched comparisons. Keep the directory in place because the policy
includes absolute paths. Use `model` instead of `fixture` below to inspect a
completed local model experiment. The existing read-only Home panel uses the
same three operator settings as manual trials. To preview only synthetic data
without changing your installed service, use a fresh home and unused port.

```bash
mkdir -m 700 "$RUN/preview"
export AGAM_HISTORY_ROOT="$RUN/fixture"
export AGAM_HISTORY_CWD="$AGAM_HISTORY_ROOT/atlas"
export AGAM_HISTORY_AGENT=codex
HOME="$RUN/preview" AGAM_UI_PORT=24271 .venv/bin/python -m agam.web &
server=$!
# When the server is listening, open it from this interactive operator shell.
HOME="$RUN/preview" AGAM_UI_PORT=24271 .venv/bin/agam ui
# After inspection, stop only this preview.
kill "$server"
unset AGAM_HISTORY_ROOT AGAM_HISTORY_CWD AGAM_HISTORY_AGENT
```

The preview home has no agent hooks or live graph, so Home may flag missing
setup. The trial panel requires no hooks. The UI never accepts a root or model
from a browser request. Only matched synthetic pairs contribute to their
scenario and run type. Manual trials retain their existing totals.

## Graph reports

```bash
agam kg receipts
agam kg consolidate --days 180
agam kg dependencies cache-policy --direction both --depth 2 --limit 20
```

`dependencies` follows current incoming or outgoing relationships from one
operator graph entity. Each result includes a shortest recorded path and
available evidence such as tests, files and decisions. Choose `incoming`,
`outgoing` or `both`, one to three hops and up to 50 results. A `truncated` flag
indicates incomplete output. The report does not read the referenced files.

For vocabulary that differs from the entity name, store `alias`, `aliases`,
`symbol`, `identifier`, `file` or `path` properties as plain text or a JSON array.
Prompt recall checks those references in each permitted store and prioritizes
relevant neighbors based on the task. The lookup is bounded to 1,024 property
rows and can miss additional entries. Republish to update selected vaults.
An operator report cannot be used to expand a scoped reader's grants.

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
