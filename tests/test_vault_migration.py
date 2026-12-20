"""Copy-only migration tests for pre-registry vault layouts."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from agam.knowledge_scopes import load_active_manifest, resolve_scope_db
from agam.vault_migration import VaultMigrationError, migrate_fixed_layout
from agam.vault_registry import VaultRole, initialize_registry, load_registry
from agam.vaults import VaultCatalog


SCHEMA = Path(__file__).parents[1] / "knowledge" / "graph-schema.sql"
_LEGACY_PREFIX = {
    "portable-guidance": "[PORTABLE]",
    "portable-solutions": "[PORTABLE]",
    "restricted": "[RESTRICTED]",
}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_store(database: Path, descriptions: tuple[str, ...]) -> dict:
    """Build a store the way the pre-registry materializer published it."""
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.executescript(SCHEMA.read_text(encoding="utf-8"))
    for index, description in enumerate(descriptions, 1):
        connection.execute(
            "INSERT INTO entities(id,name,type,description,created,updated) "
            "VALUES(?,?,?,?,?,?)",
            (index, f"entry-{index}", "pattern",
             description, "2026-01-01", "2026-01-02"),
        )
        connection.execute(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)",
            (index, "origin", "synthetic", "2026-01-02"),
        )
    if len(descriptions) > 1:
        connection.execute(
            "INSERT INTO relationships(source_id,target_id,relation,created) "
            "VALUES(1,2,'relates_to','2026-01-02')"
        )
    for table in ("entities_fts", "entities_fts_v2"):
        connection.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
    connection.commit()
    counts = {
        "entities": connection.execute("SELECT count(*) FROM entities").fetchone()[0],
        "relationships": connection.execute(
            "SELECT count(*) FROM relationships"
        ).fetchone()[0],
        "properties": connection.execute(
            "SELECT count(*) FROM properties"
        ).fetchone()[0],
    }
    connection.close()
    return {"sha256": _sha(database), **counts}


def _published_legacy_state(
    tmp_path: Path,
    descriptions: dict[str, tuple[str, ...]] | None = None,
    portable: tuple[str, str] = ("portable-guidance", "portable-solutions"),
) -> Path:
    """The fixed three-store layout with the privacy prefixes it really used."""
    root = tmp_path / "scopes"
    version = "v-old"
    if descriptions is None:
        descriptions = {
            scope: (f"{prefix} {scope} alpha lesson", f"{prefix} {scope} beta note")
            for scope, prefix in _LEGACY_PREFIX.items()
        }
    stores = {}
    for old_id, rows in descriptions.items():
        database = root / old_id / version / "graph.db"
        stores[old_id] = {
            "path": f"{old_id}/{version}/graph.db",
            **_build_store(database, rows),
        }
    _write(
        root / "config.json",
        {
            "profiles": {
                "portable": {"scopes": list(portable)},
                "everything": {"scopes": list(descriptions)},
            },
            "agents": {
                "codex": {
                    "ceiling": list(portable),
                    "profile": "portable",
                    "recall": True,
                    "boot-injection": False,
                    "capture": False,
                },
                "claude": {
                    "ceiling": list(descriptions),
                    "profile": "everything",
                    "recall": True,
                    "boot-injection": True,
                    "capture": True,
                },
            },
        },
    )
    _write(
        root / "manifests" / f"{version}.json",
        {"version": version, "stores": stores, "model": "haiku"},
    )
    _write(
        root / "active.json",
        {"version": version, "manifest": f"manifests/{version}.json"},
    )
    return root


def _write(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _legacy_state(tmp_path: Path) -> Path:
    root = tmp_path / "scopes"
    version = "v-old"
    stores = {}
    labels = {"legacy-a": "[PORTABLE]", "legacy-b": "[PORTABLE]", "legacy-c": "[RESTRICTED]"}
    for index, (old_id, label) in enumerate(labels.items(), 1):
        database = root / old_id / version / "graph.db"
        rows = tuple(f"{label} synthetic note {n}" for n in range(index))
        stores[old_id] = {
            "path": f"{old_id}/{version}/graph.db",
            **_build_store(database, rows),
        }
    _write(
        root / "config.json",
        {
            "profiles": {"portable": {"scopes": ["legacy-a", "legacy-b"]}},
            "agents": {
                "codex": {
                    "ceiling": ["legacy-a", "legacy-b"],
                    "profile": "portable",
                    "recall": True,
                    "boot-injection": False,
                    "capture": False,
                }
            },
        },
    )
    _write(
        root / "manifests" / f"{version}.json",
        {"version": version, "stores": stores, "model": "haiku"},
    )
    _write(
        root / "active.json",
        {"version": version, "manifest": f"manifests/{version}.json"},
    )
    return root


def test_dry_run_reports_mapping_without_writing(tmp_path):
    root = _legacy_state(tmp_path)

    summary = migrate_fixed_layout(root, apply=False)

    assert summary.status == "dry-run"
    assert summary.vaults == 3
    assert summary.copied_stores == 0
    assert not (root / "registry.json").exists()


def test_apply_copies_stores_and_retains_original_artifacts(tmp_path):
    root = _legacy_state(tmp_path)
    original = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.glob("legacy-*/v-old/graph.db")
    }

    summary = migrate_fixed_layout(root, apply=True)

    registry = load_registry(root / "registry.json")
    assert registry.for_role(VaultRole.GUIDANCE).name == "Guidance"
    assert registry.for_role(VaultRole.SOLUTIONS).name == "Solutions"
    assert summary.status == "migrated"
    assert summary.copied_stores == 3
    assert all(path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in original.items())
    active = json.loads((root / "active.json").read_text())
    manifest = json.loads((root / active["manifest"]).read_text())
    assert set(manifest["stores"]) == {vault.id for vault in registry.active}
    assert all((root / entry["path"]).exists() for entry in manifest["stores"].values())
    assert any((root / "migration-backups").iterdir())


def test_migration_is_idempotent_after_registry_exists(tmp_path):
    root = _legacy_state(tmp_path)
    first = migrate_fixed_layout(root, apply=True)

    second = migrate_fixed_layout(root, apply=True)

    assert first.version == second.version
    assert second.status == "already-migrated"
    assert second.copied_stores == 0


def test_recovers_registry_created_before_legacy_layout_was_migrated(tmp_path):
    root = _legacy_state(tmp_path)
    premature = initialize_registry(
        root / "registry.json",
        guidance_name="My Craft",
        solutions_name="Repair Library",
        agents=("codex",),
    )
    protected_ids = tuple(vault.id for vault in premature.vaults)

    preview = migrate_fixed_layout(root)

    assert preview.status == "dry-run"
    assert preview.vaults == 3

    migrated = migrate_fixed_layout(root, apply=True)
    registry = load_registry(root / "registry.json")
    assert migrated.status == "migrated"
    assert tuple(vault.id for vault in registry.vaults[:2]) == protected_ids
    assert [vault.name for vault in registry.vaults] == [
        "My Craft",
        "Repair Library",
        "Vault 1",
    ]
    assert registry.agents["codex"] == protected_ids
    backup = next((root / "migration-backups").iterdir())
    assert (backup / "registry.json").exists()


def test_rejects_path_shaped_legacy_store_id(tmp_path):
    root = _legacy_state(tmp_path)
    manifest_path = root / "manifests" / "v-old.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["stores"]["../escape"] = manifest["stores"].pop("legacy-c")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(VaultMigrationError, match="invalid_legacy_metadata"):
        migrate_fixed_layout(root)


def test_migrated_legacy_prefixes_are_readable_through_the_catalog(tmp_path):
    root = _published_legacy_state(tmp_path)

    migrate_fixed_layout(root, apply=True)

    registry = load_registry(root / "registry.json")
    catalog = VaultCatalog(root, agent="claude")
    assert len(registry.active) == 3
    for vault in registry.active:
        entities = catalog.entities(vault.id)
        assert len(entities) == 2
        assert all(
            entity.description.startswith(f"[VAULT:{vault.id}] ")
            for entity in entities
        )
        assert not any(
            "[PORTABLE]" in entity.description or "[RESTRICTED]" in entity.description
            for entity in entities
        )
    codex = VaultCatalog(root, agent="codex")
    guidance = registry.for_role(VaultRole.GUIDANCE).id
    assert {entity.description for entity in codex.entities(guidance)} == {
        f"[VAULT:{guidance}] portable-guidance alpha lesson",
        f"[VAULT:{guidance}] portable-guidance beta note",
    }


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): _sha(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _neutral_descriptions() -> dict[str, tuple[str, ...]]:
    return {
        scope: (f"{prefix} zephyr {index} lesson", f"{prefix} quartz {index} note")
        for index, (scope, prefix) in enumerate(_LEGACY_PREFIX.items())
    }


def test_dry_run_of_published_layout_writes_nothing(tmp_path):
    root = _published_legacy_state(tmp_path)
    before = _tree(root)

    summary = migrate_fixed_layout(root)

    assert summary.status == "dry-run"
    assert _tree(root) == before


def test_migration_keeps_sources_and_backup_byte_identical(tmp_path):
    root = _published_legacy_state(tmp_path)
    sources = {path: _sha(path) for path in root.glob("*/v-old/graph.db")}
    metadata = {
        name: _sha(root / relative)
        for name, relative in (
            ("config.json", "config.json"),
            ("active.json", "active.json"),
            ("v-old.json", "manifests/v-old.json"),
        )
    }

    migrate_fixed_layout(root, apply=True)

    backup = next((root / "migration-backups").iterdir())
    backup_files = {path: _sha(path) for path in backup.iterdir()}
    assert {path.name: digest for path, digest in backup_files.items()} == metadata
    assert {path: _sha(path) for path in sources} == sources
    assert len(sources) == 3
    assert migrate_fixed_layout(root, apply=True).status == "already-migrated"
    assert {path: _sha(path) for path in sources} == sources
    assert {path: _sha(path) for path in backup.iterdir()} == backup_files


def test_migrated_manifest_matches_relabelled_destinations(tmp_path):
    root = _published_legacy_state(tmp_path)

    migrate_fixed_layout(root, apply=True)

    manifest = load_active_manifest(root / "active.json", scope_root=root)
    assert manifest is not None
    assert manifest["registry_sha256"] == _sha(root / "registry.json")
    for scope, entry in manifest["stores"].items():
        database = resolve_scope_db(
            scope, manifest, root / "active.json", scope_root=root
        )
        assert database == (root / entry["path"]).resolve()
        assert entry["sha256"] == _sha(database)
        assert (entry["entities"], entry["relationships"], entry["properties"]) == (
            2,
            1,
            2,
        )
        assert sorted(p.name for p in database.parent.iterdir()) == ["graph.db"]
        connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        try:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            connection.close()
    assert not list(root.glob(".*"))


def test_migrated_full_text_index_matches_relabelled_descriptions(tmp_path):
    root = _published_legacy_state(tmp_path, _neutral_descriptions())

    migrate_fixed_layout(root, apply=True)

    manifest = load_active_manifest(root / "active.json", scope_root=root)
    for entry in manifest["stores"].values():
        connection = sqlite3.connect(root / entry["path"])
        try:
            for table in ("entities_fts", "entities_fts_v2"):
                found = connection.execute(
                    f"SELECT rowid FROM {table} WHERE {table} MATCH 'zephyr'"
                ).fetchall()
                assert found == [(1,)]
                for stale in ("portable", "restricted"):
                    assert connection.execute(
                        f"SELECT rowid FROM {table} WHERE {table} MATCH ?",
                        (stale,),
                    ).fetchall() == []
                connection.execute(
                    f"INSERT INTO {table}({table}) VALUES('integrity-check')"
                )
        finally:
            connection.close()


def test_general_label_stays_readable_in_a_protected_vault(tmp_path):
    descriptions = _neutral_descriptions()
    descriptions["portable-guidance"] += ("[GENERAL] shared habit",)
    root = _published_legacy_state(tmp_path, descriptions)

    migrate_fixed_layout(root, apply=True)

    guidance = load_registry(root / "registry.json").for_role(VaultRole.GUIDANCE).id
    entities = VaultCatalog(root, agent="codex").entities(guidance)
    assert "[GENERAL] shared habit" in {entity.description for entity in entities}


@pytest.mark.parametrize(
    ("scope", "description", "code"),
    [
        ("restricted", "plain text without a label", "legacy_prefix_unrecognized"),
        ("restricted", "[REVIEW] sealed item", "legacy_prefix_unrecognized"),
        ("restricted", "[teamx] lowercase label", "legacy_prefix_unrecognized"),
        ("restricted", "[TeamX] mixed-case label", "legacy_prefix_unrecognized"),
        ("restricted", "[TEAM2] digit in label", "legacy_prefix_unrecognized"),
        ("restricted", "[TEAM-X] hyphen in label", "legacy_prefix_unrecognized"),
        ("restricted", "[] empty label", "legacy_prefix_unrecognized"),
        ("restricted", "[TEAMX]glued text", "legacy_prefix_unrecognized"),
        ("portable-solutions", "[TEAMX] other label", "legacy_prefix_unrecognized"),
        ("portable-guidance", "[HOME_STUFF] other", "legacy_prefix_unrecognized"),
        (
            "restricted",
            "[VAULT:vault_000000000000000000000000] foreign",
            "legacy_prefix_unrecognized",
        ),
        ("restricted", "[GENERAL] not allowed in custom", "legacy_prefix_mismatch"),
        ("restricted", "[PORTABLE] wrong access class", "legacy_prefix_mismatch"),
        ("portable-solutions", "[RESTRICTED] would leak", "legacy_prefix_mismatch"),
    ],
)
def test_unmappable_label_fails_closed_and_a_corrected_rerun_succeeds(
    tmp_path, scope, description, code
):
    descriptions = _neutral_descriptions()
    descriptions[scope] += (description,)
    root = _published_legacy_state(tmp_path, descriptions)
    premature = initialize_registry(
        root / "registry.json",
        guidance_name="Guidance",
        solutions_name="Solutions",
        agents=("codex",),
    )
    before = {
        path: digest
        for path, digest in _tree(root).items()
        if not path.startswith("migration-backups")
    }

    with pytest.raises(VaultMigrationError, match=code):
        migrate_fixed_layout(root, apply=True)

    after = {
        path: digest
        for path, digest in _tree(root).items()
        if not path.startswith("migration-backups")
    }
    assert after == before
    assert not list(root.glob("vault_*")) and not list(root.glob(".*"))

    database = root / scope / "v-old" / "graph.db"
    database.unlink()
    database.parent.rmdir()
    manifest_path = root / "manifests" / "v-old.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["stores"][scope].update(
        _build_store(database, descriptions[scope][:-1])
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert migrate_fixed_layout(root, apply=True).status == "migrated"
    registry = load_registry(root / "registry.json")
    assert tuple(vault.id for vault in registry.vaults[:2]) == tuple(
        vault.id for vault in premature.vaults
    )
    catalog = VaultCatalog(root, agent="claude")
    assert all(len(catalog.entities(vault.id)) == 2 for vault in registry.active)


@pytest.mark.parametrize("label", ["[TEAMX]", "[HOME_STUFF]", "[RESTRICTEDX]"])
def test_other_uppercase_label_is_relabelled_in_a_restricted_vault(tmp_path, label):
    descriptions = _neutral_descriptions()
    descriptions["restricted"] += (f"{label} older layout note",)
    root = _published_legacy_state(tmp_path, descriptions)

    migrate_fixed_layout(root, apply=True)

    registry = load_registry(root / "registry.json")
    custom = next(v for v in registry.active if v.role is VaultRole.CUSTOM)
    descriptions_after = {
        entity.description
        for entity in VaultCatalog(root, agent="claude").entities(custom.id)
    }
    assert f"[VAULT:{custom.id}] older layout note" in descriptions_after


def test_older_four_store_layout_migrates_and_is_readable(tmp_path):
    descriptions = {
        "scope-one": ("[GENERAL] zephyr craft habit", "[GENERAL] quartz craft note"),
        "scope-two": ("[GENERAL] zephyr repair fix", "[GENERAL] quartz repair note"),
        "scope-three": ("[TEAMX] zephyr team detail", "[TEAMX] quartz team note"),
        "scope-four": ("[HOME_STUFF] zephyr home detail", "[HOME_STUFF] quartz note"),
    }
    root = _published_legacy_state(
        tmp_path, descriptions, portable=("scope-one", "scope-two")
    )

    summary = migrate_fixed_layout(root, apply=True)

    assert summary.status == "migrated" and summary.copied_stores == 4
    registry = load_registry(root / "registry.json")
    manifest = load_active_manifest(root / "active.json", scope_root=root)
    assert manifest is not None and set(manifest["stores"]) == {
        vault.id for vault in registry.active
    }
    catalog = VaultCatalog(root, agent="claude")
    for vault in registry.active:
        database = resolve_scope_db(
            vault.id, manifest, root / "active.json", scope_root=root
        )
        assert database is not None
        assert manifest["stores"][vault.id]["sha256"] == _sha(database)
        entities = catalog.entities(vault.id)
        assert len(entities) == 2
        expected = (
            "[GENERAL] " if vault.role is not VaultRole.CUSTOM else f"[VAULT:{vault.id}] "
        )
        assert all(entity.description.startswith(expected) for entity in entities)
        connection = sqlite3.connect(database)
        try:
            for table in ("entities_fts", "entities_fts_v2"):
                assert connection.execute(
                    f"SELECT rowid FROM {table} WHERE {table} MATCH 'zephyr'"
                ).fetchall() == [(1,)]
        finally:
            connection.close()
