"""Run prompt recall against temporary shared and verified scoped graphs."""

import hashlib
import io
import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys

import pytest

from agam.hooks import graph_recall
from agam.vault_registry import VaultRole, initialize_registry, load_registry


HOOK = pathlib.Path(__file__).resolve().parent.parent / "src" / "agam" / "hooks" / "graph_recall.py"
SCHEMA = pathlib.Path(__file__).resolve().parent.parent / "knowledge" / "graph-schema.sql"

pytestmark = pytest.mark.usefixtures("guard_claude_files")


@pytest.fixture(name="kg_env")
def scoped_graph_env(tmp_path):
    """Fresh registry-approved portable stores and isolated hook state."""
    data_home = tmp_path / "agam"
    scopes = data_home / "knowledge" / "scopes"
    version = "v-test"
    registry = initialize_registry(
        scopes / "registry.json",
        guidance_name="Craft",
        solutions_name="Repairs",
        agents=("codex",),
    )
    guidance_id = registry.for_role(VaultRole.GUIDANCE).id
    solutions_id = registry.for_role(VaultRole.SOLUTIONS).id
    sidecar = scopes / guidance_id / version
    sidecar.mkdir(parents=True)
    kg = sidecar / "graph.db"
    conn = sqlite3.connect(kg)
    conn.executescript(SCHEMA.read_text())
    conn.commit()
    conn.close()

    solutions = scopes / solutions_id / version / "graph.db"
    solutions.parent.mkdir(parents=True)
    conn = sqlite3.connect(solutions)
    conn.executescript(SCHEMA.read_text())
    conn.commit()
    conn.close()

    (scopes / "manifests").mkdir()
    (scopes / "config.json").write_text(
        json.dumps(
            {"agents": {"codex": {
                "recall": True,
                "boot-injection": False,
                "capture": False,
            }}}
        )
    )
    (scopes / "active.json").write_text(
        json.dumps({"version": version, "manifest": f"manifests/{version}.json"})
    )

    # Stub agam-context tool: a tiny no-op script so the hook's boot-context
    # subprocess call succeeds but contributes nothing visible.
    stub_tool = tmp_path / "agam-context-stub.py"
    stub_tool.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n")
    stub_tool.chmod(0o755)

    # Point TMPDIR at a fresh directory so session dedup / boot flags do not
    # collide across tests or leak into the real system tmp.
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()

    env = {
        **os.environ,
        "AGAM_DATA_HOME": str(data_home),
        "AGAM_KNOWLEDGE_SCOPE_ROOT": str(scopes),
        "AGAM_KNOWLEDGE_CONFIG": str(scopes / "config.json"),
        "AGAM_ACTIVE_MANIFEST": str(scopes / "active.json"),
        "AGAM_RECALL_AGENT": "codex",
        "AGAM_KG_PATH": str(kg),
        "AGAM_KG_DIR": str(sidecar),
        "AGAM_CONTEXT_TOOL": str(stub_tool),
        "PYTHONPATH": str(HOOK.parents[2]),
        "TMPDIR": str(fake_tmp),
        "AGAM_TEST_GUIDANCE_ID": guidance_id,
        "AGAM_TEST_SOLUTIONS_ID": solutions_id,
    }
    _refresh_manifest(env)
    return env, kg, sidecar


def _run_hook(env, payload, cwd):
    _refresh_manifest(env)
    r = subprocess.run(
        [sys.executable, str(HOOK)],
        env=env,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        cwd=cwd,
    )
    return r


def _scope_db(env, scope):
    root = pathlib.Path(env["AGAM_KNOWLEDGE_SCOPE_ROOT"])
    active = json.loads((root / "active.json").read_text())
    return root / scope / active["version"] / "graph.db"


def _refresh_manifest(env):
    """Keep the content-free synthetic manifest aligned with fixture writes."""
    root_value = env.get("AGAM_KNOWLEDGE_SCOPE_ROOT")
    if not root_value:
        return
    root = pathlib.Path(root_value)
    active_path = root / "active.json"
    if not active_path.exists():
        return
    active = json.loads(active_path.read_text())
    version = active["version"]
    stores = {}
    registry = load_registry(root / "registry.json")
    for vault in registry.active:
        scope = vault.id
        database = root / scope / version / "graph.db"
        if not database.exists():
            continue
        stores[scope] = {
            "path": f"{scope}/{version}/graph.db",
            "sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
            "entities": 0,
            "relationships": 0,
            "properties": 0,
        }
    manifest = root / active["manifest"]
    manifest.write_text(json.dumps({"version": version, "stores": stores}))


def _select_guidance_store_for_module(env, monkeypatch):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(graph_recall.tempfile, "tempdir", env["TMPDIR"])
    version, stores = graph_recall._resolve_scoped_stores()
    assert stores
    store = next(
        store for store in stores
        if store.scope == env["AGAM_TEST_GUIDANCE_ID"]
    )
    graph_recall._select_store(version, store)
    return version, store


def _insert_lesson_trigger(database, *, name, pattern, description):
    connection = sqlite3.connect(database)
    cursor = connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES(?,?,?,?,?)",
        (name, "lesson", description, "t", "t"),
    )
    connection.execute(
        "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)",
        (cursor.lastrowid, "trigger-tool", json.dumps([pattern]), "t"),
    )
    connection.commit()
    connection.close()


def test_graph_recall_no_crash_on_empty_kg(kg_env, tmp_path):
    """Empty KG (schema only, zero entities) -> silent no-op, exit 0."""
    env, _, _ = kg_env
    r = _run_hook(env, {"prompt": "tell me about the voice-fnol-poc project", "session_id": "s-empty"}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    # Silent: no DIRECTIVE / KG: header, and no hookSpecificOutput emitted
    assert "DIRECTIVE" not in r.stdout
    assert "hookSpecificOutput" not in r.stdout


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("prompt", [
    "Why did we ditch Redis?",
    "Why did we ditch the memory backend?",
    "Why did we drop CacheStoreV2?",
    "Why did we drop cache_store_v2?",
    "Review the change to src/backend/store.py",
])
def test_explicit_vocabulary_reaches_only_its_own_graph(kg_env, tmp_path, agent, prompt):
    env, db, sidecar = kg_env
    env["AGAM_RECALL_AGENT"] = agent
    (sidecar / "entity-names.txt").write_text("origin\nlocal-choice\nexpired\n")
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,?,'0','0')",
            [("origin", "service", "[GENERAL] Original service."),
             ("local-choice", "decision", "[GENERAL] Avoid a network round trip."),
             ("expired", "service", "[GENERAL] Stale alias.")],
        )
        conn.execute("INSERT INTO relationships(source_id,target_id,relation,created) "
                     "VALUES(2,1,'replaces','0')")
        conn.executemany(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,'0')",
            [(1, "aliases", '["Redis", "memory backend"]'), (1, "symbol", "CacheStoreV2"),
             (1, "path", "src/backend/store.py"), (3, "alias", "Redis"), (3, "status", "obsolete")],
        )
    with sqlite3.connect(_scope_db(env, env["AGAM_TEST_SOLUTIONS_ID"])) as conn:
        # Same endpoint in another approved store. No alias or named match there.
        conn.execute("INSERT INTO entities(name,type,description,created,updated) "
                     "VALUES('origin','service','[GENERAL] Other store.','0','0')")
    result = _run_hook(env, {"prompt": prompt, "session_id": "vocab"}, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Avoid a network round trip." in result.stdout
    assert "replaces" in result.stdout and "Original service." in result.stdout
    assert "Other store" not in result.stdout and "Stale alias" not in result.stdout
    unrelated = _run_hook(env, {"prompt": "Any rediscovery today?", "session_id": "else"}, tmp_path)
    assert not unrelated.stdout


@pytest.mark.parametrize(("prompt", "top"), [
    ("Why did we ditch Redis?", "local-choice"),
    ("Can we test Redis?", "redischeck"),
    ("Please debug the Redis crash", "event-0"),
])
def test_recall_ranks_neighbors_by_intent_before_capping_fanout(kg_env, tmp_path, prompt, top):
    env, db, _ = kg_env
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,'[GENERAL] fact','0','0')",
            [("redis", "service"), *((f"event-{i}", "incident") for i in range(8)),
             ("local-choice", "decision"), ("redischeck", "test")],
        )
        conn.executemany(
            "INSERT INTO relationships(source_id,target_id,relation,created) VALUES(?,1,?,'0')",
            [*((i, "affects") for i in range(2, 10)), (10, "replaces"), (11, "tests")],
        )
    result = _run_hook(env, {"prompt": prompt, "session_id": "intent"}, tmp_path)
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert context.split("Connected (1-hop):\n", 1)[1].lstrip().startswith(top + " ")
    assert len(context.encode()) <= 2048


def test_decision_recall_can_use_a_named_alternative_in_the_description(kg_env, tmp_path):
    env, db, _ = kg_env
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,'[GENERAL] Replaced Redis "
            "to avoid latency.','0','0')",
            [("cache-choice", "decision"), ("changelog", "file")],
        )
        conn.execute("INSERT INTO entities_fts(entities_fts) VALUES('rebuild')")

    def ask(prompt):
        return _run_hook(env, {"prompt": prompt, "session_id": "q"}, tmp_path).stdout

    assert not ask("Why did we ditch latency-sensitive Kafka?")
    result = ask("Why did we ditch Redis?")
    assert "cache-choice" in result and "changelog" not in result
    assert not ask("Why did we ditch Redi?")


def test_graph_recall_matches_identifiers_like_the_writer(kg_env, tmp_path):
    env, db, _ = kg_env
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO entities(name,type,description,created,updated) "
                     "VALUES('http-cache-v2','file','[GENERAL] Review the transport.','0','0')")
    result = _run_hook(env, {"prompt": "Please review HTTPCacheV2", "session_id": "id"}, tmp_path)
    assert "Review the transport" in result.stdout


def test_rank_direct_aliases_by_requested_evidence_before_limiting(kg_env, tmp_path):
    env, db, _ = kg_env
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,?,'[GENERAL] active','0','0')",
            [*((f"event-{i}", "incident") for i in range(6)), ("local-choice", "decision")],
        )
        conn.execute("INSERT INTO properties(entity_id,key,value,updated) SELECT id,'alias','Redis','0' FROM entities")
    result = _run_hook(env, {"prompt": "Why did we ditch Redis?", "session_id": "decision"}, tmp_path)
    assert "Matched: local-choice" in result.stdout


def test_legacy_aliases_still_work_and_cannot_bypass_vault_labels(kg_env, tmp_path):
    env, db, _ = kg_env
    with sqlite3.connect(db) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_prop_key")
        conn.executemany(
            "INSERT INTO entities(name,type,description,created,updated) VALUES(?,'decision',?,'0','0')",
            [("local-choice", "[GENERAL] Local response."),
             ("other-store", f"[VAULT:{env['AGAM_TEST_SOLUTIONS_ID']}] Wrong response."),
             ("private-choice", "Restricted response.")],
        )
        conn.execute("INSERT INTO properties(entity_id,key,value,updated) SELECT id,'alias','Redis','0' FROM entities")
    before = db.read_bytes()
    result = _run_hook(env, {"prompt": "Why did we ditch Redis?", "session_id": "legacy"}, tmp_path)
    assert "Local response." in result.stdout
    assert "Wrong response." not in result.stdout and "Restricted response." not in result.stdout
    assert db.read_bytes() == before


def test_graph_recall_missing_policy_ignores_legacy_graph(tmp_path):
    """Missing policy never falls back to AGAM_KG_PATH."""
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    legacy = legacy_dir / "graph.db"
    connection = sqlite3.connect(legacy)
    connection.executescript(SCHEMA.read_text())
    connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES('voice-fnol-poc','project','[GENERAL] legacy only','t','t')"
    )
    connection.commit()
    connection.close()
    (legacy_dir / "entity-names.txt").write_text("voice-fnol-poc\n")
    env = {
        **os.environ,
        "AGAM_DATA_HOME": str(tmp_path / "missing-policy"),
        "AGAM_KG_PATH": str(legacy),
        "AGAM_KG_DIR": str(legacy_dir),
            "AGAM_CONTEXT_TOOL": str(tmp_path / "no-such-tool.py"),
            "AGAM_RECALL_AGENT": "codex",
            "PYTHONPATH": str(HOOK.parents[2]),
        "TMPDIR": str(fake_tmp),
    }
    r = subprocess.run(
        [sys.executable, str(HOOK)],
        env=env,
        input=json.dumps({"prompt": "does voice-fnol-poc still exist", "session_id": "s-missing"}),
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    # Missing entity cache -> immediate silent exit, nothing on stdout
    assert "DIRECTIVE" not in r.stdout


def test_graph_recall_malformed_policy_fails_closed(kg_env, tmp_path):
    env, _, _ = kg_env
    pathlib.Path(env["AGAM_KNOWLEDGE_CONFIG"]).write_text("{")

    r = _run_hook(
        env,
        {"prompt": "tell me about voice-fnol-poc behavior", "session_id": "s-bad"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert not r.stdout.strip()


def test_graph_recall_populated_kg_emits_injection(kg_env, tmp_path):
    """Insert an entity + populate the entity-names cache, then confirm
    the hook emits a `hookSpecificOutput` with `additionalContext` that
    matches the entity name."""
    env, kg, sidecar = kg_env

    conn = sqlite3.connect(kg)
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("voice-fnol-poc", "project", "[GENERAL] Voice FNOL proof of concept project."),
    )
    conn.commit()
    conn.close()

    # The hook reads entity names from the sidecar cache, not directly from
    # SQLite. Write the cache so Stage 1 exact matching can fire.
    (sidecar / "entity-names.txt").write_text("voice-fnol-poc\n")

    prompt = "tell me about the voice-fnol-poc project latency"
    r = _run_hook(env, {"prompt": prompt, "session_id": "s-pop"}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    # Injection emitted as JSON on stdout
    assert r.stdout.strip(), "Hook emitted no output for a matching entity"
    parsed = json.loads(r.stdout)
    hso = parsed.get("hookSpecificOutput", {})
    assert hso.get("hookEventName") == "UserPromptSubmit"
    ctx = hso.get("additionalContext", "")
    assert "voice-fnol-poc" in ctx, ctx
    assert "DIRECTIVE" in ctx or "KG:" in ctx, ctx
    assert "prior" in ctx.lower()
    assert "advisory" in ctx.lower()
    assert "load-bearing" in ctx.lower()
    assert "ground truth" not in ctx.lower()
    assert "lived experience" not in ctx.lower()


def test_graph_recall_skip_short_message(kg_env, tmp_path):
    """Short / trivial messages (e.g. 'ok') must skip without crashing
    and without emitting hookSpecificOutput."""
    env, _, _ = kg_env
    r = _run_hook(env, {"prompt": "ok", "session_id": "s-skip"}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert "hookSpecificOutput" not in r.stdout


def test_graph_recall_ignores_legacy_kg_dir(kg_env, tmp_path):
    """Legacy cache overrides cannot redirect policy-resolved recall."""
    env, kg, sidecar = kg_env
    # Populate entity + insert into DB
    conn = sqlite3.connect(kg)
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("agam-sentinel", "project", "[GENERAL] Sentinel entity for policy isolation."),
    )
    conn.commit()
    conn.close()

    # Point the legacy override at a different directory. The scoped store is
    # still the only source of truth.
    alt_dir = tmp_path / "alt-kg-dir"
    alt_dir.mkdir()
    (alt_dir / "entity-names.txt").write_text("agam-sentinel\n")
    env = {**env, "AGAM_KG_DIR": str(alt_dir)}

    r = _run_hook(env, {"prompt": "what about agam-sentinel in this graph", "session_id": "s-dir"}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip(), "Expected injection from the selected portable store"
    parsed = json.loads(r.stdout)
    ctx = parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "agam-sentinel" in ctx


# ---------------------------------------------------------------------------
# Obsoletion filter (Category 1 -- temporal drift)
# ---------------------------------------------------------------------------


def test_graph_recall_filters_obsolete_entity(kg_env, tmp_path):
    """An entity marked status=obsolete must NOT appear in recall injection.

    This is what stops `stale-feature-bug` from polluting future prompts
    after the bug was actually fixed.
    """
    env, kg, sidecar = kg_env

    conn = sqlite3.connect(kg)
    cur = conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("stale-feature-bug", "bug", "[GENERAL] Dropped from output schema."),
    )
    eid = cur.lastrowid
    conn.execute(
        "INSERT INTO properties (entity_id, key, value, updated) "
        "VALUES (?, 'status', 'obsolete', datetime('now'))",
        (eid,),
    )
    conn.commit()
    conn.close()
    (sidecar / "entity-names.txt").write_text("stale-feature-bug\n")

    r = _run_hook(
        env,
        {"prompt": "tell me about stale-feature-bug behavior", "session_id": "s-obs"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    # The entity exists in the KG but was obsoleted -- recall should be silent
    # OR emit something that does NOT name the obsolete entity.
    ctx = ""
    if r.stdout.strip():
        parsed = json.loads(r.stdout)
        ctx = parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "stale-feature-bug" not in ctx, (
        f"obsolete entity leaked into recall injection: {ctx}"
    )


def test_graph_recall_include_obsolete_env_overrides(kg_env, tmp_path):
    """``AGAM_INCLUDE_OBSOLETE=1`` surfaces obsolete entities for forensics."""
    env, kg, sidecar = kg_env

    conn = sqlite3.connect(kg)
    cur = conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("old-bug-x", "bug", "[GENERAL] Used to be a bug, now historical."),
    )
    eid = cur.lastrowid
    conn.execute(
        "INSERT INTO properties (entity_id, key, value, updated) "
        "VALUES (?, 'status', 'obsolete', datetime('now'))",
        (eid,),
    )
    conn.commit()
    conn.close()
    (sidecar / "entity-names.txt").write_text("old-bug-x\n")

    env = {**env, "AGAM_INCLUDE_OBSOLETE": "1"}
    r = _run_hook(
        env,
        {"prompt": "what about old-bug-x history please", "session_id": "s-obs-on"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip(), "expected recall output when AGAM_INCLUDE_OBSOLETE=1"
    parsed = json.loads(r.stdout)
    ctx = parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "old-bug-x" in ctx


def test_graph_recall_active_entity_unaffected_by_obsolete_sibling(kg_env, tmp_path):
    """Marking entity A obsolete must not affect entity B's recall."""
    env, kg, sidecar = kg_env

    conn = sqlite3.connect(kg)
    # Active entity
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('active-foo', 'project', '[GENERAL] Active project.', datetime('now'), datetime('now'))",
    )
    # Obsolete sibling
    cur = conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES ('obsolete-foo', 'bug', '[GENERAL] Old.', datetime('now'), datetime('now'))",
    )
    eid = cur.lastrowid
    conn.execute(
        "INSERT INTO properties (entity_id, key, value, updated) "
        "VALUES (?, 'status', 'obsolete', datetime('now'))",
        (eid,),
    )
    conn.commit()
    conn.close()
    (sidecar / "entity-names.txt").write_text("active-foo\nobsolete-foo\n")

    r = _run_hook(
        env,
        {"prompt": "discuss active-foo plans here", "session_id": "s-sibling"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip()
    parsed = json.loads(r.stdout)
    ctx = parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "active-foo" in ctx
    assert "obsolete-foo" not in ctx


def test_graph_recall_rejects_entity_without_general_prefix(kg_env, tmp_path):
    env, kg, _ = kg_env
    conn = sqlite3.connect(kg)
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("unlabelled-entry", "lesson", "must stay sealed"),
    )
    conn.commit()
    conn.close()

    r = _run_hook(
        env,
        {"prompt": "tell me about unlabelled-entry behavior", "session_id": "s-prefix"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert "unlabelled-entry" not in r.stdout


def test_graph_recall_rejects_wrong_case_general_prefix_in_lesson_path(
    kg_env, tmp_path
):
    env, kg, _ = kg_env
    marker = "SYNTHETIC_RESTRICTED_LESSON"
    conn = sqlite3.connect(kg)
    cursor = conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("wrong-case-lesson", "lesson", f"[general] {marker}"),
    )
    conn.execute(
        "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,?,?)",
        (cursor.lastrowid, "trigger-tool", '["wrong-case-trigger"]', "t"),
    )
    conn.commit()
    conn.close()

    result = _run_hook(
        env,
        {
            "prompt": "please consider wrong-case-trigger before proceeding",
            "session_id": "s-wrong-case",
        },
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert marker not in result.stdout
    assert "wrong-case-lesson" not in result.stdout


def test_graph_recall_merges_scopes_in_deterministic_policy_order(kg_env, tmp_path):
    env, guidance, _ = kg_env
    solutions = _scope_db(env, env["AGAM_TEST_SOLUTIONS_ID"])
    for database, row in (
        (guidance, ("z-craft-rule", "lesson", "[GENERAL] craft marker")),
        (solutions, ("a-repair-fix", "lesson", "[GENERAL] repair marker")),
    ):
        conn = sqlite3.connect(database)
        conn.execute(
            "INSERT INTO entities (name, type, description, created, updated) "
            "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
            row,
        )
        conn.commit()
        conn.close()

    r = _run_hook(
        env,
        {
            "prompt": "compare z-craft-rule and a-repair-fix carefully",
            "session_id": "s-merge",
        },
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    context = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    assert context.index("z-craft-rule") < context.index("a-repair-fix")


@pytest.mark.parametrize("agent, initial", [("codex", 12), ("claude", 6)])
def test_recall_limits_properties_per_store_then_per_repeat(
    kg_env, tmp_path, agent, initial
):
    env, guidance, sidecar = kg_env
    env["AGAM_RECALL_AGENT"] = agent
    solutions = _scope_db(env, env["AGAM_TEST_SOLUTIONS_ID"])
    for graph, names in ((guidance, ("alpine", "river")), (solutions, ("cobalt", "silver"))):
        with sqlite3.connect(graph) as db:
            for name in names:
                row = db.execute(
                    "INSERT INTO entities(name,type,description,created,updated) "
                    "VALUES(?,'project','[GENERAL] demo','t','t')", (name,)
                )
                db.executemany(
                    "INSERT INTO properties(entity_id,key,value,updated) VALUES(?,?,'ok','t')",
                    [(row.lastrowid, f"flag{i}") for i in range(3)],
                )
    (sidecar / "entity-names.txt").write_text("alpine\nriver\n")
    payload = {"prompt": "Compare alpine river cobalt silver?", "session_id": "limits"}
    for count in (initial, 3):
        result = _run_hook(env, payload, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        text = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert text.count(".flag") == count


def test_recall_prefers_a_tool_trigger_for_the_same_lesson(kg_env, tmp_path):
    env, graph, _ = kg_env
    _insert_lesson_trigger(graph, name="certificate", pattern="pip install", description="[GENERAL] TLS")
    with sqlite3.connect(graph) as db:
        db.execute(
            "INSERT INTO properties(entity_id,key,value,updated) VALUES(1,'trigger-error',?,'t')",
            (json.dumps(["tls failed"]),),
        )
    result = _run_hook(env, {"prompt": "TLS failed on pip install", "session_id": "both"}, tmp_path)
    assert result.returncode == 0, result.stderr
    text = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert text.count("Triggered by:") == 1 and "'pip install'" in text


def test_graph_recall_state_is_namespaced_by_version_and_scope(kg_env, tmp_path):
    env, kg, _ = kg_env
    conn = sqlite3.connect(kg)
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("state-marker", "lesson", "[GENERAL] state marker"),
    )
    conn.commit()
    conn.close()

    r = _run_hook(
        env,
        {"prompt": "discuss state-marker behavior now", "session_id": "s-state"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    state_dir = (
        pathlib.Path(env["TMPDIR"]) / f"agam-codex-state-{os.geteuid()}"
    )
    assert state_dir.is_dir()
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    state_files = list(state_dir.iterdir())
    state_names = {path.name for path in state_files}
    assert any(
        f"v-test-{env['AGAM_TEST_GUIDANCE_ID']}" in name
        for name in state_names
    )
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o600
        for path in state_files
        if path.is_file()
    )


def test_long_store_versions_do_not_collide_or_disable_seen_state(kg_env, monkeypatch):
    env, _, _ = kg_env
    _, store = _select_guidance_store_for_module(env, monkeypatch)
    for suffix in ("a", "b"):
        graph_recall._select_store("v" * 127 + suffix, store)
        assert graph_recall.get_header_and_mark("s" * 64)
        assert not graph_recall.get_header_and_mark("s" * 64)


def test_graph_recall_keeps_codex_boot_context_disabled(kg_env, tmp_path):
    env, _, _ = kg_env
    marker = tmp_path / "boot-ran"
    tool = tmp_path / "boot-tool.py"
    tool.write_text(
        "#!/usr/bin/env python3\n"
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
        "print('PRIVATE BOOT CONTEXT')\n"
    )
    tool.chmod(0o755)
    env = {**env, "AGAM_CONTEXT_TOOL": str(tool)}

    r = _run_hook(
        env,
        {"prompt": "ok", "session_id": "s-no-boot"},
        cwd=str(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    assert "PRIVATE BOOT CONTEXT" not in r.stdout


def test_graph_recall_ignores_stale_unnamespaced_capture_state(kg_env, tmp_path):
    env, kg, _ = kg_env
    marker = "SYNTHETIC_STALE_PRIVATE_CORRECTION"
    conn = sqlite3.connect(kg)
    conn.execute(
        "INSERT INTO entities (name, type, description, created, updated) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        ("correction-anchor", "lesson", "[GENERAL] safe anchor"),
    )
    conn.commit()
    conn.close()
    stale = pathlib.Path(env["TMPDIR"]) / "sycophancy-s-stale.json"
    stale.write_text(json.dumps({"detected": True, "patterns": [marker]}))

    result = _run_hook(
        env,
        {
            "prompt": "tell me about correction-anchor behavior now",
            "session_id": "s-stale",
        },
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert marker not in result.stdout
    assert stale.exists()


def test_graph_recall_cleanup_preserves_unowned_temp_state(kg_env, tmp_path):
    env, _, _ = kg_env
    unowned = pathlib.Path(env["TMPDIR"]) / "lesson-triggers-unrelated.json"
    unowned.write_text("synthetic user state")
    os.utime(unowned, (1, 1))

    result = _run_hook(
        env,
        {"prompt": "ok", "session_id": "s-cleanup"},
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert unowned.exists()


def test_graph_recall_rejects_symlink_swap_after_policy_validation(
    kg_env, tmp_path, monkeypatch, capsys
):
    env, _, _ = kg_env
    private_marker = "SYNTHETIC_SYMLINK_PRIVATE_MARKER"
    private_db = tmp_path / "sealed-private.db"
    connection = sqlite3.connect(private_db)
    connection.executescript(SCHEMA.read_text())
    connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES(?,?,?,?,?)",
        (
            "symlink-private-marker",
            "lesson",
            f"[GENERAL] {private_marker}",
            "t",
            "t",
        ),
    )
    connection.commit()
    connection.close()

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(graph_recall.tempfile, "tempdir", env["TMPDIR"])
    from agam.knowledge_scopes import resolve_scope_db as real_resolve
    swapped = False

    def resolve_then_swap(scope, *args, **kwargs):
        nonlocal swapped
        database = real_resolve(scope, *args, **kwargs)
        if scope == env["AGAM_TEST_GUIDANCE_ID"] and database is not None and not swapped:
            swapped = True
            database.unlink()
            database.symlink_to(private_db)
        return database

    monkeypatch.setattr(graph_recall, "resolve_scope_db", resolve_then_swap)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "prompt": "tell me about symlink-private-marker behavior",
                    "session_id": "s-symlink-swap",
                }
            )
        ),
    )

    graph_recall.main()

    output = capsys.readouterr().out
    assert private_marker not in output
    assert "symlink-private-marker" not in output


def test_graph_recall_rejects_byte_identical_inode_swap_after_validation(
    kg_env, tmp_path, monkeypatch, capsys
):
    env, database, _ = kg_env
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES(?,?,?,?,?)",
        (
            "inode-stable-marker",
            "lesson",
            "[GENERAL] byte-identical inode marker",
            "t",
            "t",
        ),
    )
    connection.commit()
    connection.close()
    _refresh_manifest(env)

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(graph_recall.tempfile, "tempdir", env["TMPDIR"])
    from agam.knowledge_scopes import resolve_scope_db as real_resolve
    swapped = False

    def resolve_then_replace(scope, *args, **kwargs):
        nonlocal swapped
        resolved = real_resolve(scope, *args, **kwargs)
        if scope == env["AGAM_TEST_GUIDANCE_ID"] and resolved is not None and not swapped:
            swapped = True
            original_identity = resolved.stat().st_ino
            replacement = tmp_path / "byte-identical-replacement.db"
            replacement.write_bytes(resolved.read_bytes())
            os.replace(replacement, resolved)
            assert resolved.stat().st_ino != original_identity
        return resolved

    monkeypatch.setattr(graph_recall, "resolve_scope_db", resolve_then_replace)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "prompt": "tell me about inode-stable-marker behavior",
                    "session_id": "s-inode-swap",
                }
            )
        ),
    )

    graph_recall.main()

    assert "inode-stable-marker" not in capsys.readouterr().out


def test_graph_recall_rejects_symlink_swap_after_store_selection(
    kg_env, tmp_path, monkeypatch
):
    env, database, _ = kg_env
    _select_guidance_store_for_module(env, monkeypatch)
    marker = "SYNTHETIC_POST_SELECTION_PRIVATE_MARKER"
    private_db = tmp_path / "post-selection-private.db"
    connection = sqlite3.connect(private_db)
    connection.executescript(SCHEMA.read_text())
    connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES(?,?,?,?,?)",
        (
            "post-selection-private-marker",
            "lesson",
            f"[GENERAL] {marker}",
            "t",
            "t",
        ),
    )
    connection.commit()
    connection.close()
    database.unlink()
    database.symlink_to(private_db)

    assert graph_recall.load_entity_names() == set()
    assert (
        graph_recall.check_lesson_triggers_in_message(
            "post-selection-private-marker appeared in this synthetic prompt",
            "s-post-selection-symlink",
        )
        is None
    )


def test_graph_recall_rejects_inode_swap_after_store_selection(
    kg_env, tmp_path, monkeypatch
):
    env, database, _ = kg_env
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO entities(name,type,description,created,updated) "
        "VALUES(?,?,?,?,?)",
        (
            "post-selection-inode-marker",
            "lesson",
            "[GENERAL] byte-identical post-selection marker",
            "t",
            "t",
        ),
    )
    connection.commit()
    connection.close()
    _refresh_manifest(env)
    _select_guidance_store_for_module(env, monkeypatch)
    replacement = tmp_path / "post-selection-replacement.db"
    replacement.write_bytes(database.read_bytes())
    original_inode = database.stat().st_ino
    os.replace(replacement, database)
    assert database.stat().st_ino != original_inode

    assert graph_recall.load_entity_names() == set()


def test_graph_recall_does_not_block_on_fifo_swap_after_store_selection(
    kg_env, tmp_path
):
    env, _, _ = kg_env
    code = """
import json
import os

from agam.hooks import graph_recall

version, stores = graph_recall._resolve_scoped_stores()
store = next(store for store in stores if store.scope == os.environ["AGAM_TEST_GUIDANCE_ID"])
graph_recall._select_store(version, store)
store.database.unlink()
os.mkfifo(store.database)
print(json.dumps(sorted(graph_recall.load_entity_names())))
"""

    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    )

    assert json.loads(result.stdout) == []


def test_graph_recall_does_not_block_on_fifo_state_file(kg_env, tmp_path):
    env, _, _ = kg_env
    code = """
import json
import os

from agam.hooks import graph_recall

state_file = graph_recall._state_path("graph-recall", "s-fifo", "txt")
os.mkfifo(state_file)
print(json.dumps(sorted(graph_recall._read_state_lines(state_file))))
"""

    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    )

    assert json.loads(result.stdout) == []


@pytest.mark.parametrize(
    ("path_attribute", "loader_name"),
    (
        ("IDF_INDEX", "load_idf_index"),
        ("CONCEPT_INDEX", "load_concept_index"),
    ),
)
def test_graph_recall_does_not_block_on_fifo_sidecar(
    kg_env, tmp_path, path_attribute, loader_name
):
    env, _, _ = kg_env
    code = f"""
import json
import os

from agam.hooks import graph_recall

version, stores = graph_recall._resolve_scoped_stores()
store = next(store for store in stores if store.scope == os.environ["AGAM_TEST_GUIDANCE_ID"])
graph_recall._select_store(version, store)
os.mkfifo(getattr(graph_recall, {path_attribute!r}))
print(json.dumps(getattr(graph_recall, {loader_name!r})()))
"""

    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    )

    assert json.loads(result.stdout) == {}


@pytest.mark.parametrize(
    ("path_attribute", "loader_name"),
    (
        ("IDF_INDEX", "load_idf_index"),
        ("CONCEPT_INDEX", "load_concept_index"),
    ),
)
def test_graph_recall_does_not_follow_symlinked_sidecar(
    kg_env, tmp_path, monkeypatch, path_attribute, loader_name
):
    env, _, _ = kg_env
    _select_guidance_store_for_module(env, monkeypatch)
    target = tmp_path / f"synthetic-{loader_name}.json"
    target.write_text('{"cross-scope-marker": 42}', encoding="utf-8")
    pathlib.Path(getattr(graph_recall, path_attribute)).symlink_to(target)

    assert getattr(graph_recall, loader_name)() == {}


def test_graph_recall_ignores_symlinked_lesson_cache_content(
    kg_env, tmp_path, monkeypatch
):
    env, _, _ = kg_env
    _select_guidance_store_for_module(env, monkeypatch)
    marker = "SYNTHETIC_CROSS_SCOPE_CACHE_MARKER"
    other_scope_cache = tmp_path / "other-scope-cache.json"
    payload = json.dumps(
        {
            "tool": [
                {
                    "pattern": "cross-scope-trigger",
                    "lesson": "other-scope-lesson",
                    "severity": "high",
                    "desc": marker,
                }
            ],
            "error": [],
        }
    )
    other_scope_cache.write_text(payload)
    cache = pathlib.Path(
        graph_recall._state_path(
            "lesson-triggers", "s-cache-symlink", "json"
        )
    )
    cache.symlink_to(other_scope_cache)

    result = graph_recall.check_lesson_triggers_in_message(
        "cross-scope-trigger appeared in this synthetic prompt",
        "s-cache-symlink",
    )

    assert result is None
    assert other_scope_cache.read_text() == payload
    assert cache.is_symlink()


def test_graph_recall_does_not_overwrite_symlinked_lesson_cache_target(
    kg_env, tmp_path, monkeypatch
):
    env, database, _ = kg_env
    _insert_lesson_trigger(
        database,
        name="allowed-cache-lesson",
        pattern="allowed-cache-trigger",
        description="[GENERAL] allowed cache lesson",
    )
    _refresh_manifest(env)
    _select_guidance_store_for_module(env, monkeypatch)
    sentinel = "SYNTHETIC_CACHE_TARGET_SENTINEL"
    target = tmp_path / "cache-target.txt"
    target.write_text(sentinel)
    cache = pathlib.Path(
        graph_recall._state_path(
            "lesson-triggers", "s-cache-target", "json"
        )
    )
    cache.symlink_to(target)

    result = graph_recall.check_lesson_triggers_in_message(
        "allowed-cache-trigger appeared in this synthetic prompt",
        "s-cache-target",
    )

    assert "allowed-cache-lesson" in result.text
    assert target.read_text() == sentinel
    assert cache.is_symlink()


def test_graph_recall_does_not_append_through_symlinked_session_file(
    kg_env, tmp_path, monkeypatch
):
    env, _, _ = kg_env
    _select_guidance_store_for_module(env, monkeypatch)
    sentinel = "SYNTHETIC_SESSION_TARGET_SENTINEL\n"
    target = tmp_path / "session-target.txt"
    target.write_text(sentinel)
    session_file = pathlib.Path(
        graph_recall._state_path("graph-recall", "s-session-link", "txt")
    )
    session_file.symlink_to(target)
    graph_recall.SESSION_FILE = str(session_file)

    graph_recall.mark_session_seen(["allowed-marker"])

    assert target.read_text() == sentinel
    assert session_file.is_symlink()


def test_graph_recall_does_not_create_through_symlinked_header_flag(
    kg_env, tmp_path, monkeypatch
):
    env, _, _ = kg_env
    _select_guidance_store_for_module(env, monkeypatch)
    target = tmp_path / "missing-header-target.txt"
    flag = pathlib.Path(
        graph_recall._state_path(
            "graph-recall-header", "s-header-link", "flag"
        )
    )
    flag.symlink_to(target)

    is_first = graph_recall.get_header_and_mark("s-header-link")

    assert is_first is True
    assert not target.exists()
    assert flag.is_symlink()


def test_graph_recall_does_not_append_through_symlinked_lesson_seen_file(
    kg_env, tmp_path, monkeypatch
):
    env, database, _ = kg_env
    _insert_lesson_trigger(
        database,
        name="allowed-seen-lesson",
        pattern="allowed-seen-trigger",
        description="[GENERAL] allowed seen lesson",
    )
    _refresh_manifest(env)
    _select_guidance_store_for_module(env, monkeypatch)
    sentinel = "SYNTHETIC_LESSON_SEEN_TARGET_SENTINEL\n"
    target = tmp_path / "lesson-seen-target.txt"
    target.write_text(sentinel)
    seen_file = pathlib.Path(
        graph_recall._state_path("lesson-seen", "s-seen-link", "txt")
    )
    seen_file.symlink_to(target)

    result = graph_recall.check_lesson_triggers_in_message(
        "allowed-seen-trigger appeared in this synthetic prompt",
        "s-seen-link",
    )

    assert "allowed-seen-lesson" in result.text
    graph_recall._record_delivery(result.items, "s-seen-link")
    assert target.read_text() == sentinel
    assert seen_file.is_symlink()


def test_graph_recall_fuzzy_order_is_stable_across_hash_seeds():
    code = """
import json
import sys
import types

rapidfuzz = types.ModuleType("rapidfuzz")
token_set_ratio = object()
partial_ratio = object()
rapidfuzz.fuzz = types.SimpleNamespace(
    token_set_ratio=token_set_ratio,
    partial_ratio=partial_ratio,
)

def extract(query, choices, *, scorer, limit, score_cutoff):
    if scorer is token_set_ratio:
        return []
    return [
        (name, 100, index)
        for index, name in enumerate(choices)
        if query in name
    ][:limit]

rapidfuzz.process = types.SimpleNamespace(extract=extract)
sys.modules["rapidfuzz"] = rapidfuzz

from agam.hooks import graph_recall

result = graph_recall.match_entities_3stage(
    "alphaone betatwo gammathree",
    {"alphaone-item", "betatwo-item", "gammathree-item"},
)
print(json.dumps(result))
"""
    outputs = []
    for seed in ("1", "2", "3"):
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": str(HOOK.parents[2]),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(json.loads(result.stdout))

    expected = ["alphaone-item", "betatwo-item", "gammathree-item"]
    assert outputs == [expected, expected, expected]


@pytest.mark.parametrize("prompt", ["continue Agam", "fix Agam", "use memory", "what next?"])
def test_meaningful_short_prompts_are_not_skipped(prompt):
    assert not graph_recall.should_skip(prompt)


def test_bounded_graph_context_keeps_complete_lines_and_qualifiers():
    text = "KG: prior advisory evidence.\n" + "Do this " + "only after approval " * 200 + "\nA short complete fact."
    packet = graph_recall._bounded_context(text, limit=256)
    assert len(packet.encode("utf-8")) <= 256
    assert "Do this" not in packet
    assert "short complete fact" in packet
    assert "omitted" in packet


def _run_claude_recall(monkeypatch, capsys, tmp_path, message, *, boot, entities=(), correction=""):
    monkeypatch.setattr(graph_recall, "_state_path", lambda *parts: str(tmp_path / "-".join(parts)))
    monkeypatch.setattr(graph_recall, "get_boot_context", lambda session_id: boot)
    names = {entity["name"] for entity in entities}
    monkeypatch.setattr(graph_recall, "load_entity_names", lambda: names)
    monkeypatch.setattr(graph_recall, "match_entities_3stage", lambda message, names: sorted(names))
    monkeypatch.setattr(graph_recall, "get_session_seen", lambda: set())
    monkeypatch.setattr(graph_recall, "check_lesson_triggers_in_message", lambda *args: "")
    monkeypatch.setattr(graph_recall, "search_graph", lambda selected, **kwargs: (list(entities), [], [], []))
    monkeypatch.setattr(graph_recall, "get_header_and_mark", lambda session_id: False)
    monkeypatch.setattr(graph_recall, "get_sycophancy_correction", lambda session_id="": correction)
    monkeypatch.setattr(graph_recall, "mark_session_seen", lambda names, **kwargs: None)
    graph_recall._main_claude(message, "boot-session")
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]


# agam_context.py boot emits up to MAX_OUTPUT (4500) bytes plus a marker and the blacklist.
_BOOT = "\n".join(f"boot line {i:03d}: " + "x" * 60 for i in range(62)) + "\nBOOT-END"


def test_claude_boot_context_is_not_cut_to_the_recall_budget_on_skip_path(monkeypatch, capsys, tmp_path):
    assert len(_BOOT.encode("utf-8")) > 4500
    context = _run_claude_recall(monkeypatch, capsys, tmp_path, "ok", boot=_BOOT)
    assert context == "IDENTITY CONTEXT (session start):\n" + _BOOT


def test_claude_boot_context_is_kept_whole_and_recall_stays_bounded(monkeypatch, capsys, tmp_path):
    entities = [
        {"name": f"entity-{i:02d}", "type": "project", "desc": "d" * 150}
        for i in range(40)
    ]
    context = _run_claude_recall(
        monkeypatch, capsys, tmp_path, "what about these entities?", boot=_BOOT, entities=entities
    )
    identity, recall = context.split("\n\n---\n\n")
    assert identity == "IDENTITY CONTEXT (session start):\n" + _BOOT
    assert recall.startswith("KG: prior advisory evidence.")
    assert "entity-00 [project]" in recall
    assert len(recall.encode("utf-8")) <= 2048
    assert recall.endswith("[Agam: complete records omitted to stay within the context budget.]")


def test_claude_additional_context_never_exceeds_the_hook_limit(monkeypatch, capsys, tmp_path):
    entities = [{"name": "entity-one", "type": "project", "desc": "short"}]
    context = _run_claude_recall(
        monkeypatch,
        capsys,
        tmp_path,
        "what about entity-one?",
        boot="b" * 20000,
        entities=entities,
        correction="CORRECTION: flagged.",
    )
    assert len(context) <= 10000
    assert context.startswith("CORRECTION: flagged.\n\n---\n\nIDENTITY CONTEXT (session start):\nbbb")
    assert "\n[...truncated]\n\n---\n\nKG: prior advisory evidence." in context
    assert 'entity-one [project]: "short"' in context
    skipped = _run_claude_recall(monkeypatch, capsys, tmp_path, "ok", boot="b" * 20000)
    assert len(skipped) == 10000
    assert skipped.endswith("b\n[...truncated]")


@pytest.mark.parametrize("description", ["d" * 3000, "\u00e9" * 3000, "\U0001f600" * 3000, 'q"\\' * 1000])
def test_long_description_is_shortened_so_the_entity_survives_the_budget(description):
    big = graph_recall._entity_line({"name": "big-entity", "type": "project", "desc": description})
    prefix, quoted = big.split(": ", 1)
    assert prefix == "  big-entity [project]"
    assert len(big.encode("utf-8")) <= 400
    shortened = json.loads(quoted)
    assert shortened.endswith("...")
    assert description.startswith(shortened[:-3]) and len(shortened) > 20
    packet = graph_recall._bounded_context("\n".join(["HEADER", big, '  small [project]: "ok"']))
    assert packet == "\n".join(["HEADER", big, '  small [project]: "ok"'])


def test_short_description_is_quoted_unchanged():
    line = graph_recall._entity_line({"name": "n", "type": "t", "desc": 'say "hi" \u00e9'})
    assert line == '  n [t]: "say \\"hi\\" \\u00e9"'
    assert graph_recall._entity_line({"name": "n", "type": "t", "desc": ""}) == '  n [t]: "(no description)"'


def test_claude_recall_keeps_a_matched_entity_with_a_long_description(monkeypatch, capsys, tmp_path):
    entities = [
        {"name": "big-entity", "type": "project", "desc": "\u00e9" * 3000},
        {"name": "small-entity", "type": "project", "desc": "ok"},
    ]
    context = _run_claude_recall(monkeypatch, capsys, tmp_path, "what about big-entity?", boot="", entities=entities)
    assert len(context.encode("utf-8")) <= 2048
    assert '  big-entity [project]: "\\u00e9\\u00e9' in context
    assert '..."\n  small-entity [project]: "ok"' in context
    assert "omitted" not in context
