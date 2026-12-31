# Agam

Agam gives coding agents persistent project context. It stores a searchable SQLite graph,
identity notes and a queue of completed sessions under `~/.agam/`. Each integration
uses that data differently.

| Agent | What the standard install reads | What it writes |
|---|---|---|
| Claude Code | Shared graph on prompt submission, lessons around Bash and file edits | `Stop` updates the graph and queues qualifying sessions |
| Cursor | Shared graph through a generated workspace rule | `stop` refreshes `.cursor/rules/agam.mdc` and `sessionEnd` queues qualifying sessions |
| Codex | Published, verified vaults selected for Codex | No standard session capture or graph updates |

[Conversation history](#conversation-continuity-and-live-activity-opt-in) is a separate, opt-in
integration for all three agents. [Vault permissions](#set-up-your-vaults) govern scoped
knowledge recall. They do not restrict the shared graph used by Claude and Cursor.

[Preview the web UI](#web-ui) to see how Agam connects memories and tracks recent work.

## Install

Use a regular macOS or Linux account with Bash, [uv](https://docs.astral.sh/uv/)
and Python 3.11 or newer. uv can provision Python. Install and sign in to the agent
CLI you plan to use for background processing.

```bash
git clone https://github.com/CrypticCortex/agam.git ~/coding/agam
cd ~/coding/agam
./install.sh
uv run agam status
uv run agam doctor
```

The script checks prerequisites, runs `uv sync` and starts `agam init`.
For the rest of this guide, use `uv run agam` in the checkout or activate
`.venv` to run `agam` directly.

1. Pick agents in the wizard or repeat `--target`, for example
   `./install.sh --target claude --target cursor --target codex`.
   Without an explicit selection Agam detects available agents and falls back to Claude.
2. Fill in the new identity files. `AGAM.md` holds working preferences and lessons,
   `THISAI.md` holds goals and projects and `MUGAM.md` holds your public introduction.
3. Restart the selected clients. For Codex, [publish vaults and review the hooks and permissions](docs/architecture/codex-integration.md)
   before expecting recall. A fresh install creates the registry without publishing any data.

**Model use.** Local graph queries and history search run without a model. Bootstrap,
classification, review retries and normal background enrichment can send transcript or
graph content to the selected CLI's provider and consume account usage. Agam uses the
CLI's existing authentication. Setup does not sign you in.

### Configuration and updates

For a repeatable install, save a file such as `answers.yaml` and run
`agam init --answers answers.yaml`. Change the example paths and targets first.

```yaml
name: "Alex"
primary-goal: "Ship the migration"
projects-dir: "~/.claude/projects"
platform: linux
bootstrap-now: false
targets: [claude, cursor]
```

Choose `linux` for a systemd user timer, `mac` for launchd or `other` for manual
runs. `--target` takes priority over the YAML list. The installer rewrites
`~/.agam/config.yaml` with your answers, excluding the targets. Older files can
specify `container-mode` as `auto`, `none`, `docker` or `devcontainer`. The worker
chooses its runtime from the environment.

After updating the checkout, rerun setup for every agent you use. It refreshes
bundled scripts, prompts and hook registrations while retaining the graph and
each existing identity file. `init --force` is accepted for compatibility and
has no effect. `agam upgrade` refreshes scripts and prompts in a legacy
Claude-only installation, leaving existing identity files and the graph in
place. Use `--keep-snapshot` to retain a copy of the identity, changelog,
config and SQLite graph. A failed upgrade retains its recovery directory.

If the shared graph is missing, setup copies legacy data from `~/.claude/knowledge/`
and `~/.claude/agam/`, keeping the originals and existing shared files. A queue
created before migration is preserved.

## Bootstrap walkthrough

`agam bootstrap --days 30` scans nonempty JSONL files under `~/.claude/projects`.
Check the transcript root and cost estimate before confirming. The estimate uses
local assumptions about token counts and prices. Actual provider usage can differ.
With `bootstrap-now: true`, setup scans the configured `projects-dir` and still
asks for confirmation. Point it at a directory containing only intended transcripts.

Claude Code extracts candidates with Haiku and reconciles them with Sonnet.
Agam checkpoints progress, merges the results into the same database used by
`agam kg` and refreshes the search indexes and name cache.

| Option | Effect |
|---|---|
| `--projects PATH` | Scan a different transcript directory recursively |
| `--days N` or `--all` | Filter by modification time or scan every age |
| `--resume` or `--no-resume` | Resume by default or start a fresh pass |
| `--model-haiku NAME`, `--model-sonnet NAME` | Override the standalone defaults `haiku` and `sonnet` |
| `--yes` or `-y` | Skip the estimate confirmation |

`agam reset` previews bootstrap scratch files in `~/.claude/`. Adding `--confirm`
removes the checkpoints and candidate data while retaining the graph and identity.

## Graph maintenance

Run these commands from an operator shell outside scoped recall. `AGAM_KG_PATH`
selects an explicit database. Otherwise the graph lives under `AGAM_DATA_HOME`
(default `~/.agam`) at `knowledge/graph.db`. With no override and no shared graph,
the CLI can use an existing pre-migration `~/.claude/knowledge/graph.db`.

```bash
agam kg entity parallel-migration decision "Run migrations concurrently"
agam kg entity serial-migration decision "Run migrations one at a time"
agam supersede parallel-migration serial-migration --reason "SQLite writer lock"
agam kg query parallel-migration
agam kg search migration
agam kg prop serial-migration aliases '["writer lock", "single writer"]'
agam kg dependencies serial-migration --direction incoming --depth 2
```

Both names must exist before supersession. The old record retains its history and
points to its active successor. Use `agam obsolete NAME --reason "..."` when there
is no replacement. Default recall filters obsolete entities. Republish scoped
stores to reflect source graph changes.

- `agam kg --help` lists entity, relationship, property, traversal, lesson,
  import and export commands. `kg import` writes a batch in one transaction
  and skips references to missing entities.
- `agam tag-source --agent claude` attributes every untagged entity to Claude.
  Use it only when that attribution is accurate.
- `agam repair --dry-run` checks integrity. `agam repair` also runs `VACUUM` and
  `REINDEX`. Back up the database before maintenance.
- `agam digest --since 7` summarizes graph growth, lessons and worker activity.

### Lesson triggers in Claude Code

A lesson can have `trigger-tool`, `trigger-file` and `trigger-error` properties.
Each holds a JSON array of patterns. Claude checks Bash commands and edited
paths for case-insensitive substrings before a tool runs. After Bash, it
checks output against error patterns and treats invalid regexes as literal text.
Each hook shows up to two lessons, highest severity first. Both hooks remember
which lessons they have shown in the same session.

## Set up your vaults

New registries start with two protected roles, Guidance and Solutions, selected
for all three agents. Names can change without changing the stored IDs. A custom
vault starts restricted and unselected.

```bash
agam vault setup --guidance-name "How I Build" --solutions-name "Things That Worked"
agam vault add --name "Project North" --hint "Project North only"
agam vault list
```

Use IDs from the list with `agam vault rename ID --name "New name"`,
`agam vault archive ID` or `agam vault restore ID`. Archiving a custom vault
retains its data and removes its selections. Restoring it requires a new grant.

**Access replaces the full selection.** Repeat `--vault` for every ID to keep.
Omitting all IDs clears access. Substitute your own IDs below.

```bash
agam vault access codex --vault vault_aaaaaaaaaaaaaaaaaaaaaaaa --vault vault_bbbbbbbbbbbbbbbbbbbbbbbb
agam wire codex
agam wire codex --show
```

Use [the publication guide](docs/architecture/codex-integration.md#publish-a-snapshot)
to run `agam knowledge classify` and `agam knowledge materialize`. Refresh Codex
wiring after changing access or moving its executable. In Codex, review `/hooks`
and select `agam_scoped` in `/permissions`. Linux also offers
`agam_vaults_readonly` for lookups without workspace access.
`agam wire claude --show` and `agam wire cursor --show` report metadata.
Only Codex supports applying `agam wire`.

### Migrate an older fixed vault layout

`agam vault migrate` previews conversion. `agam vault migrate --apply` copies the
stores, converts assignment labels in the copies and keeps the originals. The
two portable roles retain their meaning. Other stores become restricted custom
vaults. Setup also detects old layouts. Check `agam vault list` and refresh
Codex wiring after migration.

## Web UI

In this fictional checkout project, both the Atlas API and the event worker
use the same rule for webhook retries. Select a memory in **Graph** to see its details.

![Agam graph showing 12 connected memories, including the Atlas API, webhook retries and the event worker](docs/images/web-graph.png)

<details>
<summary>See the Home dashboard with recent work and optional memory trials</summary>

The dashboard compares runs of the same task with and without memory.
All project data and trial results in this example are synthetic.

![Agam Home showing paired trials, recently learned lessons and work on the checkout project](docs/images/web-home.png)

</details>

The web UI listens on `http://127.0.0.1:24260`, so only your computer can reach it.
`agam init` installs a service that starts at login and restarts if it stops.
It uses launchd on macOS or a systemd user service on Linux.

To try the UI without installing the service, run `uv run python -m agam.web`
from the checkout and leave that terminal open. Once the server is running,
open the UI from a separate operator terminal.

```bash
uv run agam ui
```

The command opens the local address in your browser. If prompted, paste
the one-use code from your terminal within two minutes. The browser remembers
your sign-in for seven days. You can bookmark the address. Agam never passes
the code in a launch argument or writes it to a temporary file. Restarting the
service invalidates unused codes.

- **Home** shows what needs attention, recent work and optional [paired memory trials](docs/memory-coordination.md#measure-task-outcomes).
- **Memory** searches the graph and shows where each entry came from.
- **Graph** shows how memories connect. Hover a word to light its neighbours, drag it,
  or select it for details. **Pause** stops the motion.
- **Sessions** shows failed and waiting sessions, and the work log.
- **Vaults** shows which agent can read which vault, and entries that need one.
- **Health** checks the memory file, background sync and agent wiring.

The UI is view-only. It opens every source read-only and accepts no write requests.

Agents that are denied restricted knowledge must not read it through this port, so
every data request needs a browser key. The key is in `~/.agam/knowledge/sealed/`,
which the Codex guard and permission profile deny. The key does not stop a program
that already has full access to your files.

The service runs a copy of Agam in `~/.agam/ui/lib`. Re-run `./install.sh` after an
update to refresh it. If another program uses the port, pick a different one and
keep it set for later `agam ui` and `agam doctor` commands:

```bash
export AGAM_UI_PORT=24270
./install.sh
```

## Multi-vault TUI

Open `agam tui` and press `?` for the key guide. Overview summarizes activity.
Worklog displays `SUVADU.md`, Activity shows recent events and Health shows
diagnostics.

| View | Actions |
|---|---|
| Vaults | `n` adds, `e` renames, `A` archives or restores, `w` toggles Codex selection. Only verified selected stores expose content. |
| Sessions | `s` processes the selected session, `D` twice archives it, `d` twice requests a bulk drain across both queue formats. |
| Reviews | Enter reveals one item locally, `h` retries it with Haiku, `x` opens routing, `P` twice publishes. Unresolved items stay out of published stores. |

## How Agam runs background enrichment

Claude and Cursor queue a session after at least six user turns, evidence of
an edit and a work signal such as `fixed` or `shipped` in the last 20,000
characters. Cursor checks the transcript once at `sessionEnd`.

The worker takes an entry from `~/.agam/queue/` and updates the graph.
It normally requests a journal entry and memory proposals, appends to
`~/.agam/work-log.md` and applies accepted changes. It can still process
[older Codex entries](docs/architecture/codex-integration.md#upgrading-an-older-install).
When Codex runs as the worker, it returns structured JSON in a read-only,
ephemeral run with hooks disabled.

Run `agam watchdog` to process one batch manually. Without a suitable runtime
the queue waits. The default batch limit is 25 entries. After three failed
attempts an entry goes to `~/.agam/queue-errors/`. Inspect `~/.agam/logs/watchdog.log`
and `~/.agam/.watchdog-log` for evidence before retrying.

### Linux background processing

Agam installs `agam-watchdog.service` and `agam-watchdog.timer` under
`$XDG_CONFIG_HOME/systemd/user` (normally `~/.config/systemd/user`).
The first run starts five minutes after activation. The next starts five
minutes after the previous run finishes. The installer stores the worker
environment in `~/.agam/watchdog.env` and leaves user lingering unchanged.

```bash
systemctl --user list-timers agam-watchdog.timer
journalctl --user -u agam-watchdog.service -n 20
```

If the user manager was unavailable during installation, run `agam watchdog`
manually. Once your systemd user session is available, run
`systemctl --user daemon-reload` and `systemctl --user enable --now agam-watchdog.timer`.
On macOS, `~/Library/LaunchAgents/com.agam.watchdog.plist` schedules a five-minute interval.

### Environment variables

The worker tries a named or discovered running Claude container, then a host
CLI. For a shared install, use a trusted container with `~/.agam` mounted
read-write at `/home/node/.agam` and the relevant transcript directories
at their corresponding paths under `/home/node`, such as `/home/node/.claude/projects`.
The worker checks the shared mount before taking a session. If the mount is
missing, it tries the host CLI. With `AGAM_INVOKER=container`, or without a
host CLI, it leaves sessions queued. Legacy Claude installs use the existing
`/home/node/.claude` mount. Use `AGAM_INVOKER=host` to skip Docker discovery.

| Variables | Purpose |
|---|---|
| `AGAM_INVOKER`, legacy `AGAM_WATCHDOG_MODE` | Force `host` or `container` |
| `AGAM_CONTAINER_NAME`, `AGAM_CONTAINER_PATTERN` | Exact container name or discovery pattern, default `claude-code` |
| `AGAM_LLM_CLI_PIN`, `AGAM_LLM_CLI_PATH` | Host choice and absolute executable. Without a saved or explicit choice, try `claude`, `cursor-agent`, then `codex` |
| `AGAM_GRAPH_ONLY=1` | Skip model calls after the worker's graph update |
| `AGAM_MAX_PER_RUN`, `AGAM_MAX_RETRIES` | Set the batch and retry limits |
| `AGAM_HOME`, `AGAM_PROMPTS_DIR`, `AGAM_WORK_LOG` | Override worker state, prompt directory and journal path |

The scheduled worker uses its own environment. Rerun setup to refresh a saved
CLI path. Use `systemctl --user edit agam-watchdog.service` for Linux service overrides.

## Conversation continuity and live activity (opt-in)

Create a private history directory outside your project. Save this policy as
`~/.agam-history/config.json` with mode `0600`. Replace the example root with
your project's real absolute path. Sources define writers. Profiles define
which sources readers can see. Each agent has separate capture and recall switches.

```json
{
  "version": 1,
  "sources": {
    "app": {"root": "/absolute/path/to/app", "writers": ["claude", "codex"]}
  },
  "profiles": {
    "shared": {"sources": ["app"], "readers": ["claude", "codex"]}
  },
  "agents": {
    "claude": {"capture": true, "recall": true, "profile": "shared"},
    "codex": {"capture": true, "recall": true, "profile": "shared"}
  }
}
```

```bash
agam history wire --agent claude --root ~/.agam-history
agam history wire --agent codex --root ~/.agam-history
agam history status --agent codex --root ~/.agam-history
```

Restart each client and review new Codex hooks in `/hooks`. When upgrading, follow the
[rewire and rebuild steps](docs/memory-coordination.md#upgrade-an-existing-history)
for the current work index.
The separate `hooks/agam-continuity/` scripts capture permitted prompts and replies.
Later sessions receive recent turns as quoted evidence. To include Cursor, add
it to the relevant policy lists and agent map, then wire it. Cursor prompt events
do not deliver history packets and session-start delivery depends on the client.

Edit hooks record relative paths for Claude `Edit`, `Write`, `MultiEdit` and
`NotebookEdit`, Codex `apply_patch` and Cursor `afterFileEdit`. Shell edits are
outside this coverage. The file path determines the owning source. Claude and
Codex can warn before an overlapping edit. Cursor receives recent activity in
`.cursor/rules/agam-activity.mdc` when Agam can exclude the file from Git.
Activity packets are capped at 1,536 bytes. Traces expire after two hours or
a policy change. See the [coordination guide](docs/memory-coordination.md)
for work items, failed commands, linked worktrees and Cursor limitations.

### Continue work in another agent

A prompt like “Continue” can pick up the only active handoff. Name the item if
several are open. The CLI also gives a read-only brief for the current checkout.

```bash
agam history resume --agent codex --root ~/.agam-history --work PR-42
agam history timeline --agent codex --root ~/.agam-history --work PR-42
agam history suggest --agent codex --root ~/.agam-history --work PR-42
```

The brief brings together the objective, reported progress, next step, decisions,
failed attempts, possible answers and evidence checks. The timeline includes
superseded notes. Suggestions require confirmation. Use the
[coordination guide](docs/memory-coordination.md) to attach test results,
verify a symbol or configuration key, review suggestions, set scoped preferences
and compare task outcomes. None of these operations needs a model.

### Handoffs, failed attempts and decisions

Run inside the configured project. Use the actual session IDs and the same
work key across agents.

```bash
agam history handoff --agent claude --root ~/.agam-history --session build-1 \
  --work PR-42 --objective "Move storage" --state "Build passes" --next "Run migration tests" --open "Check rollback"
agam history failure "Parallel migration" --reason "SQLite writer lock" \
  --agent claude --root ~/.agam-history --session build-1 --work PR-42
agam history decision "Run migrations serially" --work PR-42 \
  --agent claude --root ~/.agam-history --session build-1
agam history context --agent codex --root ~/.agam-history --session review-2 --work PR-42 --turn review-turn-1
agam history search migration --agent codex --root ~/.agam-history --work PR-42
```

A captured assistant reply consisting entirely of these fields also creates a note.

```text
Work item: PR-42
State: Build passes
Next: Run migration tests
Open: Check rollback
```

Use `Open: none` when there are no questions. For a decision, follow the work
item with just `Decision: ...`. For a failure, use `Tried: ...` and
`Failed because: ...`. Each source and key keeps one current handoff and one
default decision. Give explicit decisions a separate `--topic` for each independent
choice. `--based-on EVENT_ID` protects an edit against a newer revision.
Different attempts coexist. `history resolve` retires one failure by ID.

Use [the coordination guide](docs/memory-coordination.md#review-a-handoff) to
preview exactly which evidence fits, expand an event, check a decision against
the tracked file it cites, or review a stale write. After withdrawing a session,
`agam kg impact --agent claude --session build-1` shows what still needs review.

`agam history retract --agent claude --root ~/.agam-history --session build-1`
withdraws that session from future recall and blocks recapture of its ID.
It closes graph facts supported only by that session and restores surviving
descriptions when available. Manual entries, imports, private evidence and
previously delivered packets remain. Review any listed Markdown entries and
republish affected Codex stores. See [session retraction](docs/memory-coordination.md#retract-a-session).
Use `history import` with `--file`, `--transcript-root` and `--session` to recover
an existing transcript and `history publish` to retry pending publication.
All history commands require `--agent` and `--root`.

### Measuring recall

```bash
agam history metrics --agent codex --root ~/.agam-history
agam history feedback outdated --event-id EVENT_ID --session review-2 \
  --reason "The rollback flag changed" --agent codex --root ~/.agam-history
agam history outcome passed --event-id EVENT_ID --session review-2 \
  --agent codex --root ~/.agam-history
```

Replace `EVENT_ID` with a citation from context. A receipt counts a complete
delivered event once per reader, session and turn. Use a stable `--turn`
and `--session` for measured CLI calls. `history context --explain` never
records receipts. `metrics` distinguishes automatic citations, explicit ratings
and separately reported task results. An agent can cite a wrong claim and
still finish the task. See [how to read the counts](docs/memory-coordination.md#read-the-counts).

## Troubleshooting

| Symptom | Check |
|---|---|
| Shared graph recall is empty | Run `agam kg stats`. Check `~/.claude/settings.json` or `~/.cursor/hooks.json` and the generated rule. |
| Codex recall is empty | Check `agam vault list`, `agam wire codex --show`, active publication, hook trust and the selected permission profile. |
| No background updates | Run `agam status` and `agam doctor`. Inspect worker logs and CLI authentication, then try `agam watchdog`. |
| History is unavailable | Check the policy file owner and mode, absolute project root, agent switches, readers and writers. Restart after wiring. |

## Uninstall

`agam uninstall` previews changes. Repeat `--target` to limit removal. Review
the preview and back up data before confirming.

```bash
agam uninstall --target codex
agam uninstall --target codex --confirm
```

A confirmed uninstall removes managed scripts and hook registrations for the
selected agents. It also removes managed Codex permission profiles when applicable.
The last detected agent owns the shared worker and data. By default, affected
data directories move to timestamped siblings ending in `.uninstalled-<timestamp>`.
Adding `--purge` to a confirmed uninstall permanently deletes those data directories.
The checkout, earlier backups and separate history store remain.

Hooks added by `agam history wire` stay active by default. Preview their removal
along with the selected integration using `agam uninstall --target codex --include-history-hooks`.
Repeat with `--confirm` to remove the registrations and unmodified hook copies.
Custom commands and edited copies are preserved. Restart the affected clients.

## Subcommand reference

| Area | Commands |
|---|---|
| Installation | `agam init`, `agam upgrade`, `agam uninstall` |
| Operations | `agam status`, `agam doctor`, `agam watchdog`, `agam digest`, `agam tui`, `agam ui` |
| Graph | `agam bootstrap`, `agam reset`, `agam kg`, `agam tag-source`, `agam obsolete`, `agam supersede`, `agam repair` |
| Scoped knowledge | `agam knowledge`, `agam vault`, `agam wire` |
| Conversations | `agam history` |

Run `agam COMMAND --help` for options.

## Development

```bash
uv sync --locked
uv run pytest -q
bash tests/test_install_sh.sh
```

The [CLI](src/agam/cli.py) dispatches commands. [Agent adapters](src/agam/agents/)
install [standalone hooks](src/agam/hooks/) and [tools](src/agam/tools/).
The wheel includes [prompts](prompts/), [templates](templates/) and the
[graph schema](knowledge/graph-schema.sql). Tests use synthetic fixtures and
fake model runners. The live bootstrap test requires a dedicated test environment.

See the [vault design](docs/plans/2026-07-19-user-defined-vaults-design.md),
[implementation map](docs/plans/2026-07-19-user-defined-vaults.md) and
[roadmap and research](tasks.md).

## License

[MIT](LICENSE).
