# Agam

Knowledge-graph-powered identity and context injection for Claude Code, Cursor,
and Codex. Agam keeps one local shared brain across agents: it recalls relevant
projects, services, decisions, bugs, and lessons while you work, then distills
substantive completed sessions back into the graph in the background.

## What Agam actually does

- Identity files at `~/.agam/` (AGAM.md, THISAI.md, MUGAM.md) describe who you are and what you are working on.
- A SQLite knowledge graph at `~/.agam/knowledge/graph.db` stores entities and relationships with FTS5 search.
- Claude Code and Codex use `UserPromptSubmit` hooks for prompt-specific recall. Cursor receives a refreshed always-on rule digest.
- Agent stop/session-end hooks enqueue substantive work for a shared background worker, with `source-agent` provenance preserved.
- `agam bootstrap` can seed the graph from existing Claude Code transcripts in `~/.claude/projects/`.
- Opt-in conversation continuity (`agam history wire`) gives a new session the recent turns of earlier sessions in the same project, across agents.
- With continuity wired, live activity traces tell Claude Code and Codex sessions which files other sessions are editing, with no tool call from the agent. See [Conversation continuity and live activity](#conversation-continuity-and-live-activity-opt-in).

No provider API key is required by Agam. Background enrichment reuses the
authentication of an installed agent CLI. Claude Code remains the current
engine for the optional historical bootstrap pass; ongoing enrichment can run
through Claude, Cursor Agent, or Codex.

## Prerequisites

- macOS or Linux with Bash. Automatic scheduling uses launchd on macOS and a systemd user timer on Linux. Linux also supports manual processing.
- At least one supported agent installed and authenticated on the host (Claude Code, Cursor Agent, or Codex), or Claude Code available in a devcontainer.
- [uv](https://docs.astral.sh/uv/) for Python execution.
- Python 3.11 or newer (uv will fetch one if you do not have it).
- Optional: Docker with a running Claude Code devcontainer. Docker is only needed for container-based Claude enrichment; host Claude, Cursor, and Codex modes work without it.

The installer checks the operating system and requires `uv`. It warns when no
host CLI or optional Docker runtime is detected. Authentication failures surface
when the selected CLI is first invoked.

## Install

```bash
git clone https://github.com/CrypticCortex/agam.git ~/coding/agam
cd ~/coding/agam
./install.sh
```

The wizard detects installed agents and lets you choose which ones to wire. To
wire one agent explicitly, or all three at once:

```bash
./install.sh --target codex
./install.sh --target claude --target cursor --target codex
```

Codex hook scripts are installed in Agam's owned namespace at
`~/.codex/hooks/agam/`; their registrations are merged into
`~/.codex/hooks.json` without replacing unrelated hooks. After the first Codex
launch, open `/hooks`, review the installed Agam commands, and trust them if
Codex reports that they are awaiting trust.

`install.sh` does the minimum:

1. Checks for `uv`, a supported agent CLI, Docker (optional), and a supported OS. Authentication is verified by the selected CLI when it is first invoked.
2. Runs `uv sync` to materialize the Python environment.
3. Delegates to `uv run agam init`, which is the real installer.

`agam init` is an interactive [questionary](https://github.com/tmbo/questionary) wizard. It asks a few questions (name, primary goal, projects directory, platform, and whether to bootstrap now), then:

- Renders the shared identity and configuration into `~/.agam/`.
- Merges agent-specific wiring into the selected Claude, Cursor, and/or Codex configuration without replacing unrelated hooks.
- Schedules the worker with `~/Library/LaunchAgents/com.agam.watchdog.plist` on macOS or the [Linux user timer](#linux-background-processing).
- Creates `~/.agam/knowledge/graph.db` with the FTS5 schema if it does not exist.

Re-running the installer is safe: it refreshes bundled prompts, tools, and the
selected agent wiring while preserving the identity and knowledge graph in
`~/.agam/`. After updating the source checkout, re-run it for every agent you
use:

```bash
git pull --ff-only
./install.sh --target claude --target cursor --target codex
```

Upgrades from the older Claude-specific layout are copy-migrated when
`~/.agam/knowledge/graph.db` is absent: Agam copies the legacy graph from
`~/.claude/knowledge/` and identity files from `~/.claude/agam/`, then leaves
the originals untouched. A partially created `~/.agam/` containing only
operational data such as `queue/` does not suppress this migration; those queue
entries remain in place while the legacy graph is copied.

You can also drive the wizard non-interactively by feeding it a YAML answer file:

```bash
uv run agam init --answers my-answers.yaml
```

### Linux background processing

Run `./install.sh` as your normal user. The wizard defaults to `linux` on Linux.
For an answer file, set `platform: linux`. From the checkout use `uv run agam`
in place of `agam` unless the virtual environment is active.

Agam installs `agam-watchdog.service` and `agam-watchdog.timer` under
`$XDG_CONFIG_HOME/systemd/user` (normally `~/.config/systemd/user`). It enables
the timer in your user session. The first run is five minutes after activation.
The next run is scheduled five minutes after the previous one finishes.
Agam leaves the system-wide scheduler and user lingering settings alone.

```bash
uv run agam doctor
systemctl --user list-timers agam-watchdog.timer
journalctl --user -u agam-watchdog.service -n 20
```

If the user manager is unavailable, installation still sets up the hooks and
prints a warning. Run `uv run agam watchdog` to process one batch in the
foreground. Sessions remain queued until a worker can process them. To enable
the timer later, run these commands from a systemd user session.

```bash
systemctl --user daemon-reload
systemctl --user enable --now agam-watchdog.timer
```

Re-run the installer to refresh the worker or change its selected CLI. The
installer writes its paths to `~/.agam/watchdog.env`. Use `systemctl --user
edit agam-watchdog.service` for service overrides. Uninstalling one agent
keeps the worker for the remaining agents. Removing the last agent stops the
worker and removes Agam's units. Use `uv run agam uninstall` to preview first.

**Codex on Linux** can deny reads from a selected vault when the enclosing
knowledge directory is restricted. This matches
[Codex issue #54565](https://github.com/openai/codex/issues/54565).
Run `agam wire codex` to install two selectable profiles on Linux. Keep
`agam_scoped` for workspace editing. For a vault lookup, select
`agam_vaults_readonly` in `/permissions`. That profile grants only the minimal
runtime, the Codex executable, vault metadata and selected vaults. It grants
no workspace or write access. Re-run wiring after changing the selection or
moving the Codex binary. Restart Codex and check `agam wire codex --show`.

### Set up your vaults

Agam starts with two protected portable roles and lets you choose both display
names. The names are labels, not filesystem paths; stable opaque IDs keep
renames safe.

```bash
agam vault setup \
  --guidance-name "How I Build" \
  --solutions-name "Things That Worked"
agam tui
```

You can also complete this naming step in the TUI on first launch. Add as many
restricted vaults as you need later:

```bash
agam vault add --name "Project North" --hint "knowledge only for Project North"
agam vault list
```

New custom vaults are restricted and unselected by default. Use the IDs from
`agam vault list` to grant an agent an explicit selection, then refresh its
wiring:

```bash
agam vault access codex \
  --vault vault_aaaaaaaaaaaaaaaaaaaaaaaa \
  --vault vault_bbbbbbbbbbbbbbbbbbbbbbbb
agam wire codex
agam wire codex --show
```

Replace the example IDs with your own. Renaming preserves the ID. Archiving a
custom vault removes it from active selections but retains its database; it can
be restored later.

## Bootstrap walkthrough

The bootstrap pass is optional but strongly recommended. It reads your Claude Code session transcripts and populates the knowledge graph with entities + relationships.

```bash
agam bootstrap --days 30
```

You will see a cost preview before anything bills:

```
[agam bootstrap] projects-dir: /Users/you/.claude/projects
[agam bootstrap] transcripts: 47 (days filter: 30)
[agam bootstrap] estimated tokens: ~412,000
[agam bootstrap] estimated cost: ~$0.4536
Proceed? [y/N]
```

Answer `y` to run. The pipeline has two phases:

1. **Extraction** -- Haiku reads each transcript chunk and emits candidate entities and relationships.
2. **Reconciliation** -- Sonnet merges duplicates, resolves name variants, and returns a clean payload that is written into the graph.

State is checkpointed after every transcript. If the process is interrupted (`Ctrl-C`, crash, laptop sleep), just re-run the same command; it picks up exactly where it left off:

```bash
agam bootstrap --days 30    # resumes by default
agam bootstrap --no-resume  # force a clean run
```

Useful flags:

| Flag | Default | Meaning |
|---|---|---|
| `--days N` | 30 | Only scan transcripts modified in the last N days. |
| `--all` | off | Ignore the age filter, scan everything. |
| `--projects PATH` | `~/.claude/projects` | Override the transcript root. |
| `--yes`, `-y` | off | Skip the cost confirmation prompt. |
| `--no-resume` | off | Start clean, ignore prior state. |
| `--model-haiku` | `haiku-4-5` | Extraction model slug. |
| `--model-sonnet` | `sonnet-4-6` | Reconciliation model slug. |

Cost estimation uses a 4-chars-per-token heuristic, $0.80 per 1M Haiku input tokens, and $3.00 per 1M Sonnet input tokens with ~10% of the token budget routed to reconciliation. These rates are defaults in `src/agam/bootstrap.py`; override them there if your pricing differs.

## Configuration

### `config.yaml`

Written into `~/.agam/config.yaml` by the installer:

| Field | Type | Meaning |
|---|---|---|
| `name` | string | Your preferred name, used inside identity files. |
| `primary-goal` | string | One-line direction that anchors THISAI.md. |
| `projects-dir` | path | Where your code lives. Used by boot context injection. |
| `platform` | string | `mac` for launchd, `linux` for systemd, or `other` to skip scheduler setup. |
| `container-mode` | string | `auto` for new installs. Retained for compatibility; the watchdog now resolves an invoker at run time. |

Edit this file directly and the next session picks up the changes. Re-run
`agam init` to refresh bundled prompts, hooks, and tools without replacing the
identity or graph.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `AGAM_INVOKER` | unset | Pin the cascade to a single invoker: `host` or `container`. Skip if you want auto-detect. |
| `AGAM_CONTAINER_PATTERN` | `claude-code` | Regex matched against `docker ps` rows to discover your claude-code container. |
| `AGAM_CONTAINER_NAME` | unset | Exact container name. Beats the regex above. |
| `AGAM_WATCHDOG_MODE` | unset | Legacy alias for `AGAM_INVOKER`. Honored for back-compat. |
| `AGAM_LLM_CLI_PIN` | unset | Pin host enrichment to `claude`, `cursor-agent`, or `codex`. |
| `AGAM_LLM_CLI_PATH` | unset | Absolute host CLI executable path. The installer records this path for the background worker, which can have a different `PATH` from your shell. |
| `AGAM_DATA_HOME` | `~/.agam` | Shared, agent-neutral data root. |
| `AGAM_HOME` | `~/.agam` | Legacy-compatible identity + log root override. |
| `AGAM_KG_PATH` | `~/.agam/knowledge/graph.db` | Path to the SQLite graph. |
| `AGAM_PROMPTS_DIR` | bundled | Directory holding bootstrap prompt templates. |

These overrides are mainly useful for diagnostics, tests, and non-default layouts.

## How Agam runs background enrichment

The optional historical bootstrap still invokes Claude Code. The ongoing
watchdog is agent-neutral and chooses a healthy enrichment CLI at run time:

1. A named or discovered Claude Code container, when configured and running.
2. A host CLI, preferring `claude`, then `cursor-agent`, then `codex`.
3. `AGAM_LLM_CLI_PIN=claude|cursor-agent|codex` overrides that host preference.

The installer stores the selected CLI's resolved absolute path in the macOS
launchd plist or the Linux watchdog environment file. An explicit `AGAM_LLM_CLI_PATH` must be absolute and
executable; if a stored path later becomes stale, the watchdog falls back to
the normal pin/PATH probes.

Codex enrichment runs non-interactively and ephemerally with Agam hooks disabled
for the child run, preventing a background enrichment task from recursively
enqueueing itself.

When a substantive session or turn completes:

- Its agent hook writes or refreshes a file-per-session entry in `~/.agam/queue/`.
- The scheduled worker resolves an invoker and drains the queue every few minutes.
- With no healthy invoker, the queue remains untouched and `~/.agam/logs/watchdog.log` records the failed probes for the next tick.

For Codex, each worthwhile Stop event is normalized into a distinct immutable
snapshot under `~/.agam/transcripts/codex/`. The watchdog atomically claims one
queue generation before processing it, so a newer Stop from the same session
can remain queued without replacing the transcript currently being read.
Snapshots referenced by pending, processing, retry, or dead-letter work are
protected; completed or superseded generations are pruned to the two most
recent per session while their processed audit records remain available.

To see what Agam thinks is available right now:

```bash
agam doctor
```

Use the doctor output together with `~/.agam/logs/watchdog.log` as the first stop
when automatic learning pauses. Each selected CLI owns and reports its own
authentication failures.

## Conversation continuity and live activity (opt-in)

Continuity is off until you write a policy and wire it. The policy at
`<history-root>/config.json` (mode 0644 or stricter) names *sources* (project
roots and which agents may write them), *profiles* (which sources a reader
sees) and per-agent `capture` / `recall` switches. Then wire each agent:

```bash
agam history wire --agent claude --root ~/.agam-history
agam history wire --agent codex  --root ~/.agam-history
```

Once wired:

- **Conversation continuity.** Visible prompts and replies are captured per
  source. A new session in the same source gets the recent turns of earlier
  sessions as quoted evidence. `agam history search` finds older turns.
- **Live activity traces (Claude Code and Codex).** Edit hooks record which
  files each session touches. Agents call nothing. Other sessions in the same
  source get a short "who edited what" packet at session start and on a
  prompt, but only when something changed since they last saw it. Before an
  edit, a file that another session changed more recently gets a one-line
  overlap note. A trace is recorded only after the edit runs (PostToolUse), so
  an edit that a permission prompt or another hook stops is never announced.
  The hook never blocks an edit.
  - Each trace belongs to the source that owns the *file*, not the session's
    working directory. A path under a source the agent may not write is
    dropped. Readers see only the sources in their profile.
  - Only relative paths are stored, never file content. Traces expire after
    two hours, and a policy change discards them.
  - The packet is capped at 1536 bytes. Sessions that do not fit are shown on
    the next prompt, oldest first. A broken store for one profile does not
    stop traces from reaching the others.
  - Cursor does not record or receive traces yet, because its hook injection
    is unreliable (see `cursor_stop.py`).
  - Only edit tools leave traces (Claude `Edit`/`Write`/`MultiEdit`/`NotebookEdit`,
    Codex `apply_patch`). A file changed through a shell command (`sed`, a
    heredoc, a formatter) leaves none.
  - If you wired continuity before this feature, run `agam history wire` again
    for each agent and restart it. Codex may ask you to trust the new hooks in
    `/hooks`.

### Handoffs, failed attempts and decisions

Run these commands inside a configured source directory. Replace the example
session IDs with the writing or reading agent's session ID. Use the same work
key across agents.

```bash
agam history handoff --agent claude --root ~/.agam-history --session build-1 \
  --work PR-42 --state "Build passes" --next "Run migration tests" --open "Check rollback"
agam history failure "Parallel migration" --reason "SQLite writer lock" \
  --agent claude --root ~/.agam-history --session build-1 --work PR-42
agam history decision "Run migrations serially" --work PR-42 \
  --agent claude --root ~/.agam-history --session build-1
agam history context --agent codex --root ~/.agam-history --session review-2 --work PR-42
```

An assistant's complete reply in any of these formats is indexed automatically
when the hook captures it. Each field occupies one line. Include `Open: none`
when there are no open questions.

```text
Work item: PR-42
State: Build passes
Next: Run migration tests
Open: Check rollback
```

For a failure, replace the last three lines with `Tried: ...` and
`Failed because: ...`. For a decision, use just `Decision: ...` after the
work item. Free-form prose remains ordinary searchable conversation evidence.
The latest handoff and decision replace earlier summaries for that source
and work key. Different failed approaches coexist. Repeating the same attempt
updates its explanation. Use distinct work keys for independent decisions.

Each returned note cites the authoring agent, session and event. The hooks
quote the latest handoffs and matching failures within the context budget.
`agam history search --work PR-42` narrows a search to current summaries.
Re-run `agam history wire` for existing integrations. The index covers new
publications after the upgrade.

To withdraw bad input, run `agam history retract --agent claude --root
~/.agam-history --session build-1` in its source. This hides that session's
turns and notes from subsequent recall, retains private evidence and blocks
recapture under that session ID. Earlier superseded notes stay closed. This
does not alter an independent graph database or text already delivered.

### Measuring recall

```bash
agam history metrics --agent codex --root ~/.agam-history
agam history feedback used --event-id EVENT_ID --session review-2 \
  --agent codex --root ~/.agam-history
```

A receipt counts one complete history event in a returned context packet per
agent, session and stable turn. Repeated hooks with the same IDs count once.
A context preview only records receipts when given both `--session` and
`--turn`. Text omitted to meet the byte limit is excluded. A captured reply
citing an event ID marks its latest receipt in that session as used. Explicit
`used` or `ignored` feedback updates that receipt. Unrated events stay
separate. These are evidence of delivery and citation, not a measure of answer
quality. The local ledger contains event IDs, hashed identifiers and outcomes.
Metrics are scoped to the current reader, source and policy. Cursor prompt
events do not emit a history packet. Session-start delivery depends on Cursor.

### Graph maintenance

`agam kg --help` lists the local operator commands. The tool follows
`AGAM_KG_PATH`, then the shared data home, with a fallback for legacy
installations. Leave the operator graph outside scoped agent workflows.

```bash
agam kg entity serial-migration decision "Run migrations serially"
agam supersede parallel-migration serial-migration --reason "SQLite writer lock"
agam kg query parallel-migration
```

Both entities must exist. Supersession closes the old record and records its
successor and timestamp atomically. It preserves the successor's first
`valid-from` value. Use `agam obsolete NAME` when there is no successor.
Re-materialize scoped stores after updating the source graph.

## Multi-vault TUI

Run the local dashboard with:

```bash
agam tui
```

The TUI is an operator console for Agam's physical vaults and queues:

- **Vaults** shows every user-named vault with its role, access class, state,
  count, and current Codex selection. Press `n` to add, `e` to rename, `A` to
  archive or restore, and `w` to toggle Codex access. Protected portable roles
  can be renamed but not archived. Every readable database is resolved through
  the active manifest and verified digest; there is no fallback to the legacy
  mixed graph.
- **Sessions** merges the legacy and file-per-session ingestion queues. Press
  `s` to sync one row, `D` twice to archive one row, or `d` twice to confirm a
  bulk drain.
- **Reviews** exposes unresolved classifier decisions as opaque metadata. Enter
  reveals one item locally, `h` retries only that item through Claude CLI/Haiku,
  `x` opens an explicit routing dialog, and `P` twice publishes a new immutable
  vault version. Unresolved reviews remain omitted.
- **Worklog**, **Activity**, and **Health** retain the existing operational
  evidence and diagnostics.

The animated brain can show one input wire each for Claude, Cursor, and Codex.
A wire appears only when Agam-specific hooks for that agent are installed;
having a CLI or editor installed is not enough.

The packaged CLI and the optional source-checkout shim both dispatch to
`agam.tui:main`; there is no separate private TUI implementation to drift from
the OSS code.

### Migrate an older fixed vault layout

Migration defaults to a dry run. It never opens or changes the original
stores: Agam copies each store, and in the copy only it replaces the older
privacy label at the start of each description with the new vault's
`[VAULT:<id>]` label so the vault readers accept it. A label that cannot be
mapped stops the migration before anything is activated. Agam retains the
original stores and backs up the old metadata before activation.

Installer reruns detect this migration automatically, including the recovery
case where an earlier upgrade created `registry.json` before copying the old
stores. Existing vault names, opaque IDs, and agent selections are preserved.

```bash
agam vault migrate
agam vault migrate --apply
agam vault list
agam wire codex
```

The two previously portable stores become the protected roles. Any additional
stores become restricted custom vaults with neutral temporary names that you
can rename in the TUI or with `agam vault rename`.

## Troubleshooting

Start with:

```bash
agam status
```

That prints the Agam home path, knowledge graph size, queue depth, bootstrap resume state, and the detected container name (if any). It does not touch the graph or the queue, so it is always safe to run.

Common situations:

- **`Container: (none detected)`** -- your claude-code devcontainer is not running. Start it, then re-run `agam status`. If detection still fails and you have a custom name, set `AGAM_CONTAINER_NAME` to the exact name shown by `docker ps`.
- **`no-container` lines in `~/.agam/logs/watchdog.log`** -- expected whenever the container is down. A healthy host CLI can still drain the queue.
- **Queue stuck / entries in `~/.agam/queue-errors/`** -- a session failed processing. Open the error payload to see the underlying exception. Logs:
  ```bash
  tail -n 100 ~/.agam/logs/watchdog.log
  ls ~/.agam/queue-errors/
  ```
- **`ERR: no claude-code container running` from `agam bootstrap`** -- same fix as above. Start the container and re-run; bootstrap resumes automatically.
- **Recall is not injecting anything** -- confirm the selected agent's hook wiring (`~/.claude/settings.json`, `~/.codex/hooks.json` plus `~/.codex/hooks/agam/`, or Cursor's generated rule), then confirm the graph has entities: `sqlite3 ~/.agam/knowledge/graph.db 'select count(*) from entities;'`. A fresh graph is the most common cause.

## Uninstall

Back up anything you want to keep first:

```bash
cp -r ~/.agam ~/agam-backup-$(date +%Y%m%d)
```

Preview a complete uninstall:

```bash
agam uninstall
agam uninstall --target codex          # one agent only
agam uninstall --confirm               # soft uninstall; preserves data backup
agam uninstall --confirm --purge       # permanent deletion
```

The repo at `~/coding/agam` is independent; remove it separately if you no longer want the source.

## Subcommand reference

| Command | Purpose |
|---|---|
| `agam init` | Install the shared brain and selected agent wiring. Repeat `--target` for Claude, Cursor, and/or Codex. |
| `agam bootstrap` | Scan transcripts, estimate cost, extract + reconcile into the knowledge graph. Resumable. |
| `agam status` | Print install health: paths, graph size, queue depth, container detection, resume state. |
| `agam watchdog` | Process one batch of queued sessions in the foreground. |
| `agam doctor` | Run deeper installation and invoker diagnostics. |
| `agam history` | Configure continuity, search evidence, manage work notes and inspect recall metrics. |
| `agam kg` | Inspect or update the local operator graph. |
| `agam supersede OLD NEW` | Retire a graph entity and preserve the link to its successor. |
| `agam tui` | Open the multi-vault operator console for vaults, session ingestion, sealed reviews, activity, and health. |
| `agam uninstall` | Preview or remove selected agent wiring and, when no agents remain, the shared data home. |
| `agam reset` | Remove bootstrap scratch state (`~/.claude/.agam-bootstrap-state.json` and candidates). Dry-run by default; pass `--confirm` to actually delete. Never touches identity files or the graph. |

## Project layout

```
agam/
  install.sh              -- macOS and Linux host installer. Thin wrapper over agam init.
  src/agam/
    cli.py                -- argparse entrypoint and installation commands.
    vault_cli.py          -- classification, vaults and agent wiring.
    graph_cli.py          -- graph lifecycle, maintenance and digest.
    diagnostics.py        -- installation and scheduler checks.
    uninstall.py          -- selective removal and backup.
    installer.py          -- questionary wizard + settings merge.
    bootstrap.py          -- scan, extract (Haiku), reconcile (Sonnet), durable state.
    agents/               -- Claude, Cursor, and Codex installation adapters.
    *_hooks_merger.py     -- non-destructive per-agent hook config merging.
    conversations.py      -- policy-bound conversation capture and authorized history views.
    history_view.py       -- one authorized SQLite snapshot per context packet.
    work_memory.py        -- structured work notes linked to source events.
    recall_receipts.py    -- per-reader delivery, citation and feedback counts.
    continuity.py         -- quoted history packet for a new session or prompt.
    activity.py           -- live activity traces (who edited which file) under the same policy.
    continuity_install.py -- `agam history wire`: per-agent continuity and activity hooks.
    tools/                -- shared graph, queue, context, and maintenance helpers.
    hooks/                -- PreToolUse / PostToolUse / Stop / UserPromptSubmit hook scripts.
  templates/              -- AGAM.md / THISAI.md / MUGAM.md / plist / CLAUDE.md snippet.
  prompts/                -- Bootstrap prompt templates (work-log, agam-sync).
  knowledge/
    graph-schema.sql      -- SQLite + FTS5 schema applied on first run.
  docs/research/          -- agent-memory landscape research behind the roadmap.
  tasks.md                -- ranked roadmap of memory and collaboration work.
  tests/                  -- pytest suite.
  scripts/
    test-container.sh     -- end-to-end container-mode smoke test.
```

## Roadmap

[tasks.md](tasks.md) ranks the next memory and collaboration work. The ranking
favours features that work for at least two agents and need no agent
cooperation. The evidence is in
[docs/research/2026-12-21-agent-memory-landscape.md](docs/research/2026-12-21-agent-memory-landscape.md).

## License

MIT. See [LICENSE](LICENSE) for the full text.
