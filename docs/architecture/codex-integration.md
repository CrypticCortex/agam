# Codex scoped-knowledge integration

Standard Codex recall can read verified, published vaults that the registry
selects for Codex. A fresh `agam init --target codex` installs hooks, a policy
and permission profiles. Recall stays empty until an operator publishes data.

## Security boundary

The recall hook ignores `AGAM_KG_PATH`, the shared and legacy graphs, identity
files and transcripts. Missing or invalid scope metadata disables recall.
This applies to the two standard hooks in `~/.codex/hooks/agam/`.

| Event | Handler | Behavior |
|---|---|---|
| `UserPromptSubmit` | `graph_recall.py` | Returns matching evidence from approved stores. Verify consequential claims against the project. |
| `PreToolUse` with matcher `*` | `scope_guard.py` | Checks tool access to restricted knowledge. A missing or crashed guard blocks the call. |

Standard Codex wiring has no `Stop` handler. Two other features use Codex.

- [Optional history wiring](../../README.md#conversation-continuity-and-live-activity-opt-in)
  installs additional hooks under `agam-continuity/`. Its own policy controls
  conversation capture, recall and activity.
- A background worker can use the Codex executable to process queued Claude or
  Cursor work. The worker requests structured output with hooks disabled.

## Upgrading an older install

Run `agam wire codex` to replace old commands under `~/.codex/hooks/agam/`.
Agam preserves hooks outside that directory. A previous script may remain
on disk after its registration is gone. New installs omit `codex_stop.py`
and the transcript adapter. If you registered that script yourself, use
[opt-in history](../../README.md#conversation-continuity-and-live-activity-opt-in)
for future conversation capture.

Keep any snapshots referenced by pending entries. The watchdog reads each
saved transcript path directly and retains the source agent. It needs no
capture hook to finish that work.

## Policy and selective wiring

The default root is `~/.agam/knowledge/scopes/`. Four files connect access to data.

| File | Role |
|---|---|
| `registry.json` | Names, stable IDs, roles, state, routing hints and per-agent selections |
| `config.json` | Capabilities. Standard Codex requires recall enabled, boot injection and capture disabled |
| `active.json` | Atomic pointer to one published version |
| `manifests/<version>.json` | Relative store paths, digests, model, timestamps and counts |

`AGAM_KNOWLEDGE_SCOPES` accepts comma-separated vault IDs and can only
narrow the registry grant. Unset the retired `AGAM_KNOWLEDGE_PROFILE`
variable, since its presence disables recall. Each selected vault must
pass verification. Display names never become paths or permission rules.
`agam vault access codex` replaces the complete grant, so include every ID
you intend to keep. See [vault commands](../../README.md#set-up-your-vaults).

## Classification and publication

```text
Shared graph      SQLite backup       sealed/sources/<run>.db
                                            |
                                   Claude CLI with Haiku
                                            |
                                    sealed/staging/<run>.db
                                            |
                                      validate and route
                                            |
                       scopes/<vault-id>/<version>/graph.db
                                            |
                                 manifest and active.json
```

Classification sends entity text and limited neighbor context to Claude.
The runner uses opaque item IDs and restricts tools, persistence and project
settings. A valid assignment targets one active ID. Unknown, archived,
malformed or low-confidence assignments require review. An assignment decides
where a row belongs. Access comes from the agent's separate selection.

The staging checkpoint seals the run metadata, source rows, properties,
relationships and classification decisions. Each resumed transaction refreshes
the seal. Materialization rechecks the seal, input fingerprints, schema and
timestamps before publishing. It writes one immutable store per active vault.
Descriptions carry the corresponding `[VAULT:<id>]` marker. Properties follow
their entity. Relationships and `superseded-by` references survive only if
both endpoints belong to that store. Unresolved rows remain unpublished.

## Publish a snapshot

Use a trusted operator shell with `agam` on `PATH` and an authenticated Claude
CLI. The following example uses the default data home. Run `agam vault list`
first and review the grants. The snapshot contains the full source graph.
Keep it and staging private. Classification can incur model usage.

Save the following as `publish_vaults.py` and run `python3 publish_vaults.py`.
Each execution creates a new snapshot and publishes the accepted rows if
classification succeeds without failed items.

```python
import json
import os
import sqlite3
import subprocess
import uuid
from contextlib import closing
from pathlib import Path

os.umask(0o077)
knowledge = Path.home() / ".agam" / "knowledge"
sealed = knowledge / "sealed"
run = uuid.uuid4().hex
source = sealed / "sources" / f"{run}.db"
staging = sealed / "staging" / f"{run}.db"
for directory in (source.parent, staging.parent):
    directory.mkdir(parents=True, exist_ok=True)

live = (knowledge / "graph.db").as_uri() + "?mode=ro"
with closing(sqlite3.connect(live, uri=True)) as db, closing(sqlite3.connect(source)) as copy:
    db.backup(copy)
    copy.execute("PRAGMA journal_mode=DELETE")

inputs = ["--source", str(source), "--staging", str(staging)]
summary = json.loads(subprocess.check_output([
    "agam", "knowledge", "classify", *inputs, "--model", "haiku"
]))
print(json.dumps(summary["counts"]))
if summary["counts"]["failed"]:
    raise SystemExit("Inspect the run and retry failed classifications before publication.")

subprocess.run([
    "agam", "knowledge", "materialize", *inputs,
    "--source-sha256", summary["source_sha256"],
    "--source-snapshot-sha256", summary["source_snapshot_sha256"],
    "--staging-sha256", summary["staging_sha256"],
], check=True)
```

To resume an interrupted classification, reuse the original `--source` and
`--staging` paths with `agam knowledge classify --model haiku`. Add
`--retry-failed` for failed items. Use the latest three hashes with
`agam knowledge materialize`. Never edit either database by hand. Source
changes can produce `source_changed`. A different graph needs a fresh snapshot.

The CLI reports run or version IDs, hashes, counts and error codes. Check the
counts and resolve deferred decisions in the dashboard. Publish a new version
whenever source changes should reach Codex.

## Install, trust, and permission selection

1. Run `agam wire codex` after publishing or changing grants. This refreshes
   `~/.codex/hooks.json` and the managed profiles in `~/.codex/config.toml`.
2. Restart Codex, review the absolute commands in `/hooks` and trust the ones
   you recognize. Resolve any `legacy-sandbox-conflict` before selecting a profile.
3. In `/permissions` select `agam_scoped` for workspace editing. This denies
   the knowledge root and reopens metadata and selected vault paths.
4. On Linux, `agam_vaults_readonly` provides a separate lookup profile with
   runtime, executable and selected vault read access and no workspace grant.
   See [the tracked Linux issue](https://github.com/openai/codex/issues/54565).
   Refresh wiring after moving the executable.
5. Run `agam wire codex --show`. Verify the version and expected IDs, then
   test recall with a known selected fact. The report can inspect configuration
   but cannot prove client trust or which profile is active.

The filesystem profile is the primary boundary. The tool guard adds checks for
direct and indirect knowledge access. Keep the sealed tree and unselected
vaults outside agent access.

## TUI operator boundary

`agam tui` opens as a local operator console. Vaults reads registry metadata
for the rail and opens only selected, verified stores for content. Sessions
routes a selected legacy entry to the monitor and a file generation to the
watchdog by basename. Bulk drain requires separate confirmation.

Reviews can discover the source and staging files by their published hashes
under `sealed/sources/` and `sealed/staging/`, or by a validated
`sealed/review-active.json` pointer. Only a deliberate detail action reveals
the selected row. Retries and manual routing pass through the classifier's
sealed transaction. Publishing revalidates the run and switches the active
pointer after the new version is complete.

## Verification boundary

`uv run pytest -q tests/test_scoped_knowledge_e2e.py` uses synthetic graphs,
a fake model and temporary homes. It verifies publication, wiring and exclusion
of restricted and legacy-only markers. Live authentication, hook trust and
profile selection still need a check in the actual client.

See also the [vault design](../plans/2026-07-19-user-defined-vaults-design.md)
and [implementation map](../plans/2026-07-19-user-defined-vaults.md).
