# User-defined vaults

This design records how Agam separates published knowledge. The
[implementation map](2026-07-19-user-defined-vaults.md) links each responsibility to code
and tests. The [operator guide](../architecture/codex-integration.md) covers publication.

## Registry

`~/.agam/knowledge/scopes/registry.json` stores metadata and explicit selections.
Each vault has a stable opaque ID, display name, role, access class, state and
optional routing hint. Only IDs appear in storage paths and permission grants.
Use neutral names and hints because registry metadata is visible to readers.

| Role | Initial selection | Allowed changes |
|---|---|---|
| Guidance | All three agents | Rename, change grants |
| Solutions | All three agents | Rename, change grants |
| Custom | None | Rename, change grants, archive, restore |

Guidance and Solutions are protected portable roles. A custom vault starts
restricted. Archiving removes it from selections and future publications.
Restoring preserves the ID and requires an explicit grant. Prior versions
remain on disk. Registry updates validate the complete state under a lock and
replace the file atomically.

## Classification and publication

1. An operator backs up the shared graph into the sealed source directory.
2. Haiku classifies each item against active registry choices. Unknown,
   ambiguous and malformed assignments enter review. A review decision goes
   through the same checkpoint validation and sealing code.
3. The materializer verifies the inputs and creates an immutable database
   for every active ID. Properties follow their entity. Relationships and
   successor references require both endpoints in the same vault.
4. A manifest records relative paths, hashes and counts. Publication switches
   `active.json` only after validation. Pending reviews stay out of the stores.

## Agent access

The registry records which vaults an agent may read. `config.json` records
capabilities. Scoped readers intersect the grant with the active manifest
and any narrower environment selection, then verify the selected stores.
Missing or inconsistent evidence prevents scoped recall.

Codex uses scoped recall and a tool guard. Its selectable filesystem profiles
deny the knowledge root and reopen the necessary metadata and selected stores.
Refresh wiring after a selection change and select the profile in the client.
The standard Claude and Cursor hooks still use the shared graph. The separate
[history policy](../../README.md#conversation-continuity-and-live-activity-opt-in)
controls conversation sources and readers.

## Setup and migration

`agam init` creates default roles. `agam vault setup` lets the operator rename
both. The dashboard can initialize a missing registry and manage the lifecycle.
Its `w` action changes the Codex selection. Use `agam vault access` to replace
any agent's full grant.

`agam vault migrate` previews an older fixed layout. Applying the migration
maps portable stores to their roles, assigns custom IDs to other stores and
converts labels in copies. Unmappable labels prevent activation. Setup detects
older stores even when a registry was created during an incomplete migration.
Existing names, IDs, selections and original artifacts are retained.

## Verification

The key regression case is a selected entity linked to an unselected one.
The selected database must omit both the relationship and any `superseded-by`
property naming the excluded entity. Missing metadata, failed hashes and
invalid assignment markers must also leave restricted content unreadable.
