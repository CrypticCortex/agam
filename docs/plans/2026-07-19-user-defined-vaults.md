# User-defined vaults implementation map

The July 2026 plan is implemented. Use this map to trace a vault from setup
to recall. See the [design](2026-07-19-user-defined-vaults-design.md) for the
access rules and the [operator guide](../architecture/codex-integration.md)
for a complete snapshot and publication example.

## Components

| Responsibility | Code | Regression to preserve |
|---|---|---|
| Registry and lifecycle | [Registry](../../src/agam/vault_registry.py), [CLI](../../src/agam/vault_cli.py) | Rename preserves the ID. Archive removes grants. Restore requires a new grant. |
| Installation and upgrades | [Installer](../../src/agam/installer.py), [migration](../../src/agam/vault_migration.py) | Fresh setup creates metadata. Migration retains original stores and existing selections. |
| Classification and review | [Classifier](../../src/agam/knowledge_classifier.py), [review queue](../../src/agam/review_queue.py) | Verify checkpoint seals before revealing or changing a row. |
| Publication | [Materializer](../../src/agam/knowledge_materializer.py), [schema](../../knowledge/graph-schema.sql) | Publish complete versions. Drop cross-vault links, including successor properties. |
| Scoped reads | [Policy](../../src/agam/knowledge_scopes.py), [recall](../../src/agam/hooks/graph_recall.py) | Verify selected IDs and hashes. Reject mixed or stale content. |
| Codex wiring | [Adapter](../../src/agam/agents/codex.py), [permissions](../../src/agam/codex_permissions_merger.py), [guard](../../src/agam/hooks/scope_guard.py) | Keep managed commands namespaced. Preserve unrelated hooks and permission profiles. |
| Dashboard | [TUI](../../src/agam/tui.py), [vault catalog](../../src/agam/vaults.py) | Display metadata for all vaults and open only verified, selected stores. |

The CLI routes `vault`, `knowledge` and `wire` to the same adapter module.
The [shared hooks module](../../src/agam/hook_config.py) handles grouped command
merging and atomic JSON replacement. Codex retains its stricter input reader
and guard. The [shared worker](../../src/agam/agents/_copy.py) installs
the watchdog scripts and graph updater under `~/.agam/hooks/`. The agent
adapters copy each client's hooks separately. Only
[history wiring](../../src/agam/continuity_install.py) installs conversation capture.
Test the installed scripts as well as direct imports.

## Verification

Run these from the repository root. Tests build temporary registries and SQLite
graphs, and stub model calls.

```bash
uv run pytest -q tests/test_vault_registry.py tests/test_vault_cli.py tests/test_vault_migration.py
uv run pytest -q tests/test_knowledge_classifier.py tests/test_dynamic_materializer.py tests/test_dynamic_review_queue.py
uv run pytest -q tests/test_dynamic_knowledge_scopes.py tests/test_dynamic_scope_guard.py tests/test_codex_permissions_merger.py
uv run pytest -q tests/test_dynamic_vaults.py tests/test_tui.py tests/test_scoped_knowledge_e2e.py
uv run pytest -q tests/test_run_install.py tests/test_cursor_hooks.py tests/test_watchdog_completion.py
```

Before shipping a wiring change, run the [full checks](../../README.md#development)
and try an install in an isolated home. Validate that an empty registry cannot
expose the shared graph, an unselected marker stays hidden, and renaming a
selected vault retains its path. Confirm hook trust and profile selection
separately during a live rollout.
