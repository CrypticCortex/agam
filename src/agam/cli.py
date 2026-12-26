"""User-facing ``agam`` command.

Subcommands:

- ``agam init``       -- run the installer wizard (Task 16).
- ``agam bootstrap``  -- scan transcripts, estimate cost, extract + reconcile
                          into the knowledge graph (Task 22).
- ``agam status``     -- inspect the local install (home paths, KG, queue,
                          container).
- ``agam reset``      -- remove bootstrap state / candidates. Dry-run by
                          default; ``--confirm`` actually deletes.

The CLI is a thin layer over ``agam.installer.run_wizard`` and
``agam.bootstrap.run_bootstrap``. All heavy lifting lives in those modules so
this file stays easy to test with monkeypatched dispatch functions.

Identity files and the knowledge graph are never touched by ``reset`` -- the
reset button is for bootstrap scratch state, not for nuking your Agam
install. Use ``agam init --force`` for that.
"""

from __future__ import annotations

import argparse
import os
import shutil as shutil  # compatibility for clients patching CLI path discovery
import sys
from pathlib import Path
from typing import Any


from .cli_common import SUPPORTED_AGENT_TARGETS, _dedupe_targets, _format_size, _home, _target_hint
from .diagnostics import _cmd_doctor, _configured_watchdog_cli as _configured_watchdog_cli
from .graph_cli import _cmd_digest, _cmd_obsolete, _cmd_repair, _cmd_tag_source, backfill_source_agent as backfill_source_agent
from .uninstall import _cmd_uninstall
from .vault_cli import _cmd_knowledge_classify, _cmd_knowledge_materialize, _cmd_vault, _cmd_wire, _wire_report


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _default_projects_dir() -> Path:
    return _home() / ".claude" / "projects"


def _state_path() -> Path:
    return _home() / ".claude" / ".agam-bootstrap-state.json"


def _candidates_path() -> Path:
    return _home() / ".claude" / ".agam-bootstrap-candidates.json"


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _load_answers_yaml(path: Path) -> dict[str, Any]:
    """Load a pre-built answers file for non-interactive install.

    YAML is imported lazily so the CLI can run ``status`` / ``reset`` on a
    machine where pyyaml isn't installed. The wizard proper pins pyyaml in
    its own deps, so this is just defensive.
    """
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - dep is pinned
        raise SystemExit(
            "pyyaml is required to load --answers. "
            "Install with: uv pip install pyyaml"
        ) from exc
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"--answers file must be a YAML mapping: {path}")
    return data


def _resolve_targets(args: argparse.Namespace, answers: dict[str, Any] | None) -> list[str]:
    """Decide which agents to wire: explicit flag/answers, else auto-detect.

    Precedence: ``--target`` flags > ``targets:`` in the answers YAML >
    auto-detection (with an interactive confirm/refine when possible). Falls
    back to ``["claude"]`` when nothing is detected so a bare install still does
    something sensible.
    """
    from agam.agents import detect_agents

    if getattr(args, "target", None):
        return _dedupe_targets(list(args.target))
    if answers and isinstance(answers.get("targets"), list) and answers["targets"]:
        return _dedupe_targets([str(t) for t in answers["targets"]])

    home = _home()
    detected_agents = detect_agents(home)
    detected = [a.name for a in detected_agents]
    if not detected:
        print("[agam init] no supported agent detected; defaulting to Claude.")
        return ["claude"]

    # Interactive refine when a real wizard is in play (no scripted answers).
    # Make the install scope explicit when both agents are present: the old
    # checkbox preselected everything, which made Cursor opt-out by accident.
    if answers is None and sys.stdin.isatty():
        try:
            import questionary  # type: ignore[import-not-found]

            print("[agam init] detected agents:")
            for a in detected_agents:
                print(f"  - {a.name}: {a.detect_evidence(home)}")
            if set(detected) == {"claude", "cursor"} and len(detected) == 2:
                chosen = questionary.select(
                    "Install agam for:",
                    choices=[
                        questionary.Choice("Claude only", value=["claude"]),
                        questionary.Choice("Cursor only", value=["cursor"]),
                        questionary.Choice(
                            "Both Claude + Cursor (recommended)",
                            value=["claude", "cursor"],
                        ),
                    ],
                ).ask()
            elif len(detected) > 1:
                chosen = questionary.checkbox(
                    "Install agam for:",
                    choices=[
                        questionary.Choice(
                            agent.name.title(), value=agent.name, checked=True
                        )
                        for agent in detected_agents
                    ],
                ).ask()
            else:
                print(f"[agam init] wiring detected agent: {', '.join(detected)}")
                return detected
            if chosen is None:
                return []
            return _dedupe_targets(list(chosen))
        except Exception:  # noqa: BLE001 -- non-interactive / no questionary
            pass
    if len(detected) > 1:
        print(
            f"[agam init] detected {','.join(detected)}; wiring all. "
            f"Use {_target_hint()} to limit."
        )
    else:
        print(f"[agam init] detected {detected[0]}; wiring it.")
    return detected


def _cmd_init(args: argparse.Namespace) -> int:
    # Deferred import: lets tests monkeypatch ``agam.installer.run_install``
    # without the CLI module caching the original reference.
    from agam import installer

    answers: dict[str, Any] | None = None
    if args.answers is not None:
        answers = _load_answers_yaml(Path(args.answers))

    targets = _resolve_targets(args, answers)
    if not targets:
        print("[agam init] cancelled.", file=sys.stderr)
        return 1

    try:
        result = installer.run_install(answers, targets=targets)
    except SystemExit as exc:
        msg = str(exc)
        if msg:
            print(msg, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- surface + return nonzero
        print(f"[agam init] failed: {exc}", file=sys.stderr)
        return 1

    agam_home = getattr(result, "agam_home", None)
    if agam_home is not None:
        print(f"[agam init] shared data home: {agam_home}")
    installed = getattr(result, "targets", None)
    if installed:
        print(f"[agam init] wired agents: {', '.join(installed)}")
    if getattr(result, "migration_status", None) == "migrated":
        print(f"[agam init] migrated legacy ~/.claude data into {agam_home}")

    # Load the launchd plist on macOS so the watchdog actually starts running.
    if getattr(result, "wrote_plist", False):
        import types
        home = getattr(result, "home", _home())
        _launchctl_bootstrap(
            types.SimpleNamespace(launch_agents=home / "Library" / "LaunchAgents")
        )
    if getattr(result, "wrote_systemd", False):
        from agam import linux_watchdog

        try:
            linux_watchdog.enable(result.home)
            print(f"[agam init] enabled {linux_watchdog.TIMER}")
        except OSError as exc:
            print(
                f"[agam init] WARNING: could not enable the user timer ({exc}).\n"
                f"  Start it later: {linux_watchdog.ENABLE}\n"
                "  Drain once without systemd: uv run agam watchdog",
                file=sys.stderr,
            )

    answers = getattr(result, "answers", None)

    # Auto-chain bootstrap if the user opted in during the wizard. The wizard's
    # ``bootstrap_now?`` question used to be cosmetic (recorded but never
    # actuated). For "just works" we honour it here: scaffolding lands, then
    # bootstrap fires with sane defaults. The user still gets the cost preview
    # + confirmation inside _cmd_bootstrap, so they can bail if the scan
    # surfaces a surprisingly large number of transcripts.
    bootstrap_now = bool(getattr(answers, "bootstrap_now", False)) if answers else False
    if bootstrap_now:
        print("[agam init] you opted in to bootstrap. Running it now...")
        projects_dir = getattr(answers, "projects_dir", "~/.claude/projects")
        bootstrap_args = argparse.Namespace(
            projects=str(projects_dir),
            days=30,
            all=False,
            yes=False,  # still show cost preview + confirm -- bills can sting
            resume=False,
            model_haiku="claude-haiku-4-5",
            model_sonnet="claude-sonnet-4-6",
        )
        rc = _cmd_bootstrap(bootstrap_args)
        if rc != 0:
            print(
                "[agam init] bootstrap did not complete. You can re-run it any "
                "time with: agam bootstrap --projects <dir>",
                file=sys.stderr,
            )
        # Either way init itself succeeded -- the scaffolding is in place.

    _print_install_banner(result)
    return 0


def _launchctl_bootstrap(paths: Any) -> None:
    """``launchctl bootstrap`` the agam-watchdog plist for the current GUI user.

    No-op on non-mac platforms (the launchd plist isn't written there). On
    Mac, idempotent: if the plist is already loaded, ``launchctl bootstrap``
    returns non-zero and we silently move on. Surface other failures so the
    user knows the watchdog isn't running.
    """
    import platform
    import subprocess

    if platform.system() != "Darwin":
        return
    launch_agents = getattr(paths, "launch_agents", None)
    if launch_agents is None:
        return
    plist_path = Path(launch_agents) / "com.agam.watchdog.plist"
    if not plist_path.exists():
        return
    uid = os.getuid()
    domain = f"gui/{uid}"
    # First call: ``bootstrap``. If already loaded this prints to stderr and
    # exits non-zero. We swallow that case but surface any other error.
    proc = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        print(f"[agam init] launchd watchdog loaded ({plist_path.name})")
        return
    err = (proc.stderr or proc.stdout or "").strip()
    if "already" in err.lower() or "service already" in err.lower():
        print(f"[agam init] launchd watchdog already loaded ({plist_path.name})")
        return
    # Other failures -- usually the user lacks Full Disk Access for launchctl
    # or the plist references a stale path. Print enough to debug without
    # blocking install completion.
    print(
        f"[agam init] launchctl bootstrap failed (exit {proc.returncode}): {err}. "
        f"To load the watchdog manually: "
        f"launchctl bootstrap {domain} {plist_path}",
        file=sys.stderr,
    )


def _print_install_banner(result: Any) -> None:
    """End-of-install summary so users know what to do next.

    Three pointers: verify, populate, observe. Tight on purpose -- a wall of
    text after install is friction. Skip the banner entirely if ``result``
    doesn't carry the expected attrs (test mocks).
    """
    paths = getattr(result, "paths", None)
    if paths is None:
        return
    print("")
    print("Agam is installed.")
    print("")
    print("  Verify:    agam doctor")
    print("  Populate:  agam bootstrap --projects ~/.claude/projects")
    print("  TUI:       agam tui")
    print("")
    print("Identity files live at:", getattr(paths, "agam", "~/.claude/agam/"))
    print("KG lives at:", getattr(paths, "knowledge", "~/.claude/knowledge/") )
    print("")
    print("Next Claude Code session will start using Agam automatically.")
    print("")


# ---------------------------------------------------------------------------
# bootstrap
# ---------------------------------------------------------------------------


def _prompt_yes_no(question: str) -> bool:
    """``input()``-based y/N prompt. Defaults to 'no' on anything but y/yes."""
    try:
        answer = input(question).strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    from agam import bootstrap

    projects_dir = Path(args.projects).expanduser().resolve()
    days: int | None = None if args.all else args.days

    # ----- cost preview -------------------------------------------------
    transcripts = bootstrap.scan_transcripts(projects_dir, days=days)
    total_tokens = sum(bootstrap.count_tokens_in_file(p) for p in transcripts)
    est_cost = bootstrap.estimate_cost(total_tokens)

    print(f"[agam bootstrap] projects-dir: {projects_dir}")
    print(
        f"[agam bootstrap] transcripts: {len(transcripts)} "
        f"(days filter: {days if days is not None else 'all'})"
    )
    print(f"[agam bootstrap] estimated tokens: ~{total_tokens:,}")
    print(f"[agam bootstrap] estimated cost: ~${est_cost:.4f}")

    if not transcripts:
        print("[agam bootstrap] nothing to do.")
        return 0

    # ----- confirm ------------------------------------------------------
    if not args.yes:
        if not _prompt_yes_no("Proceed? [y/N] "):
            print("[agam bootstrap] aborted by user.")
            return 1

    # ----- run ----------------------------------------------------------
    try:
        result = bootstrap.run_bootstrap(
            projects_dir,
            days=days if days is not None else 36500,  # ~100y == "all"
            model_haiku=args.model_haiku,
            model_sonnet=args.model_sonnet,
            resume=args.resume,
        )
    except SystemExit as exc:
        msg = str(exc)
        if msg:
            print(msg, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[agam bootstrap] interrupted; state saved for resume.")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[agam bootstrap] failed: {exc}", file=sys.stderr)
        return 1

    entities = result.get("entities") or []
    relationships = result.get("relationships") or []

    # ----- persist to KG -------------------------------------------------
    ent_written, rel_written = _persist_to_kg(entities, relationships)
    print(
        f"[agam bootstrap] done: {ent_written} entities, "
        f"{rel_written} relationships persisted to KG."
    )
    return 0


def _persist_to_kg(
    entities: list[dict], relationships: list[dict]
) -> tuple[int, int]:
    """Write reconciled entities and relationships into the knowledge graph.

    Uses ``agam.tools.knowledge_graph`` (which honours ``AGAM_KG_PATH``).
    Missing endpoints are created as stub entities so relationships never
    drop on the floor. Returns a ``(entities_written, relationships_written)``
    tally for the CLI's summary line.
    """
    from agam.tools import knowledge_graph as kg

    db = kg.get_db()
    ts = kg.now()

    ent_written = 0
    for e in entities:
        name = e.get("name")
        if not name:
            continue
        etype = e.get("type") or "concept"
        desc = e.get("description") or ""
        normalized = kg.normalize_name(name)
        existing = db.execute(
            "SELECT id FROM entities WHERE name = ?", (normalized,)
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE entities SET type=?, description=?, updated=? WHERE id=?",
                (etype, desc, ts, existing[0]),
            )
        else:
            db.execute(
                "INSERT INTO entities (name, type, description, created, updated) "
                "VALUES (?, ?, ?, ?, ?)",
                (normalized, etype, desc, ts, ts),
            )
            ent_written += 1

    db.commit()

    def _ensure_entity(name: str) -> int | None:
        if not name:
            return None
        normalized = kg.normalize_name(name)
        row = db.execute(
            "SELECT id FROM entities WHERE name = ?", (normalized,)
        ).fetchone()
        if row:
            return row[0]
        cur = db.execute(
            "INSERT INTO entities (name, type, description, created, updated) "
            "VALUES (?, ?, ?, ?, ?)",
            (normalized, "concept", "", ts, ts),
        )
        return cur.lastrowid

    rel_written = 0
    for r in relationships:
        src = r.get("source")
        tgt = r.get("target")
        rel = r.get("relation")
        if not (src and tgt and rel):
            continue
        src_id = _ensure_entity(src)
        tgt_id = _ensure_entity(tgt)
        if src_id is None or tgt_id is None:
            continue
        try:
            db.execute(
                "INSERT INTO relationships (source_id, target_id, relation, "
                "weight, created) VALUES (?, ?, ?, ?, ?)",
                (src_id, tgt_id, rel, 1.0, ts),
            )
            rel_written += 1
        except Exception:  # noqa: BLE001 -- dedup collision is fine
            pass

    db.commit()
    db.close()
    return ent_written, rel_written


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _cmd_watchdog(_args: argparse.Namespace) -> int:
    from agam import linux_watchdog

    try:
        return linux_watchdog.run_once(_home())
    except (OSError, ValueError) as exc:
        print(f"[agam watchdog] {exc}", file=sys.stderr)
        return 1


def _cmd_status(_args: argparse.Namespace) -> int:
    from agam import bootstrap, paths as agam_paths

    agam_dir = agam_paths.identity_dir()
    kg_path = agam_paths.kg_path()
    queue_dir = agam_paths.queue_dir()
    state = _state_path()

    print(f"Agam home:    {agam_dir}")
    print(f"  exists:     {agam_dir.exists()}")

    print(f"Knowledge DB: {kg_path}")
    if kg_path.exists():
        print(f"  size:       {_format_size(kg_path.stat().st_size)}")
    else:
        print("  size:       (missing)")

    if queue_dir.exists() and queue_dir.is_dir():
        try:
            depth = sum(1 for _ in queue_dir.iterdir())
        except OSError:
            depth = -1
        print(f"Queue:        {queue_dir} (depth: {depth})")
    else:
        print(f"Queue:        {queue_dir} (missing)")

    if sys.platform == "linux":
        from agam import linux_watchdog

        print(f"Watchdog:     {linux_watchdog.health(_home())[1]}")

    if state.exists():
        print(f"Bootstrap state: {state} (resume available)")
    else:
        print("Bootstrap state: (clean)")

    # _discover_container() shells out to ``docker ps``; it returns None
    # on every failure mode (no docker, daemon down, no match).
    container = bootstrap._discover_container()
    if container:
        print(f"Container:    {container}")
    else:
        print("Container:    (none detected)")

    codex = _wire_report("codex")
    print(
        "Codex scoped recall: "
        + ("enabled" if codex["recall-enabled"] else "disabled")
    )
    if codex["configured"]:
        print("Codex hook trust: review-required/unknown (open /hooks)")
    else:
        print("Codex hook trust: not-configured")

    return 0


# ---------------------------------------------------------------------------
# upgrade -- replace code, preserve identity + KG + config
# ---------------------------------------------------------------------------


def _cmd_upgrade(args: argparse.Namespace) -> int:
    """Upgrade Agam to the version shipped with this package.

    Replaces: hooks/, tools/agam/, agam/prompts/, settings.json hook
    registrations, the launchd plist.

    Preserves: agam/AGAM.md, agam/THISAI.md, agam/MUGAM.md, agam/config.yaml,
    knowledge/graph.db, agam/SUVADU.md.

    Differs from ``agam init --force`` in that init backs up the entire
    ``~/.claude/agam/`` directory and rebuilds it from templates -- which
    means the user loses their identity edits and KG. Upgrade is the safe
    in-place update path.
    """
    from agam import installer

    home = _home()
    paths = installer.InstallPaths.for_home(home)
    preserve = {
        "AGAM.md": paths.agam / "AGAM.md",
        "THISAI.md": paths.agam / "THISAI.md",
        "MUGAM.md": paths.agam / "MUGAM.md",
        "SUVADU.md": paths.agam / "SUVADU.md",
        "config.yaml": paths.agam / "config.yaml",
        "graph.db": paths.knowledge / "graph.db",
    }
    missing = [name for name, p in preserve.items() if not p.exists()]
    if "config.yaml" in missing:
        print(
            "[agam upgrade] no existing install found (no config.yaml). "
            "Run `agam init` for a fresh install.",
            file=sys.stderr,
        )
        return 1

    # The straightforward "preserve" mechanism: snapshot the protected files,
    # let run_wizard do its full force-overwrite, then restore. This is
    # heavier than a surgical merge but uses the well-tested installer code
    # path. Edge case: install can fail mid-way; the backup is on disk so
    # we can restore manually if needed.
    import tempfile
    snapshot_root = Path(tempfile.mkdtemp(prefix=".agam-upgrade-snap-"))
    snapshot_files: dict[str, Path] = {}
    succeeded = False
    try:
        for name, src in preserve.items():
            if src.exists():
                dst = snapshot_root / name
                shutil.copy2(src, dst)
                snapshot_files[name] = dst

        # Load existing answers to skip the wizard prompt and keep the
        # user's config as-is.
        cfg_path = paths.agam / "config.yaml"
        try:
            import yaml as _yaml  # type: ignore[import-not-found]
            existing_cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            existing_cfg = {}

        print("[agam upgrade] replacing code, preserving identity + KG...")
        installer.run_wizard(
            answers=existing_cfg or None,
            force=True,
            home=home,
        )

        # Restore preserved files. The installer wrote fresh templates over
        # them; put the user's content back. KG was also fresh-from-schema;
        # swap our snapshot back in.
        for name, snap in snapshot_files.items():
            dst = preserve[name]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap, dst)
        print(
            f"[agam upgrade] restored {len(snapshot_files)} preserved file(s)."
        )
        succeeded = True
    except Exception as exc:  # noqa: BLE001 -- surface with context
        print(
            f"[agam upgrade] failed: {exc}\n"
            f"[agam upgrade] snapshot of your data is at {snapshot_root}. "
            f"Copy files back manually if needed.",
            file=sys.stderr,
        )
        return 1
    finally:
        # Only clean the snapshot when the upgrade succeeded AND the user
        # did not pass --keep-snapshot. On failure we keep it so the user
        # can recover (the previous finally always ran rmtree, deleting the
        # snapshot the user was just told to recover from).
        if succeeded and not args.keep_snapshot:
            try:
                shutil.rmtree(snapshot_root)
            except OSError:
                pass

    print("[agam upgrade] done. Run `agam doctor` to verify.")
    return 0

# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------


def _cmd_reset(args: argparse.Namespace) -> int:
    targets = [_state_path(), _candidates_path()]
    existing = [p for p in targets if p.exists()]

    if not existing:
        print("[agam reset] nothing to remove (state + candidates already clean).")
        return 0

    if not args.confirm:
        print("[agam reset] dry run. Would remove:")
        for p in existing:
            print(f"  {p}")
        print("Re-run with --confirm to actually delete.")
        return 0

    for p in existing:
        try:
            p.unlink()
            print(f"[agam reset] removed {p}")
        except OSError as exc:
            print(f"[agam reset] failed to remove {p}: {exc}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# argparse wiring
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agam",
        description=(
            "Persistent knowledge-graph context for Claude Code, Cursor, and Codex."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    # Listed for --help only; main() dispatches it to agam.history_cli.
    sub.add_parser(
        "history",
        help="Search permitted conversations, recover transcripts, or configure continuity.",
    )

    sub.add_parser("kg", help="Manage the local operator graph. See agam kg --help.")

    # -- init
    p_init = sub.add_parser(
        "init", help="Install Agam shared brain and agent wiring."
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Back up and overwrite an existing Agam install.",
    )
    p_init.add_argument(
        "--answers",
        type=str,
        default=None,
        help="Path to a YAML file with pre-built install answers.",
    )
    p_init.add_argument(
        "--target",
        action="append",
        choices=list(SUPPORTED_AGENT_TARGETS),
        default=None,
        help="Agent(s) to wire (repeatable). Omit to auto-detect + prompt.",
    )
    p_init.set_defaults(func=_cmd_init)

    sub.add_parser(
        "watchdog", help="Process one batch of queued sessions in the foreground."
    ).set_defaults(func=_cmd_watchdog)

    # -- bootstrap
    p_boot = sub.add_parser(
        "bootstrap",
        help="Seed the knowledge graph from Claude Code session transcripts.",
    )
    age = p_boot.add_mutually_exclusive_group()
    age.add_argument(
        "--days",
        type=int,
        default=30,
        help="Only scan transcripts modified in the last N days (default 30).",
    )
    age.add_argument(
        "--all",
        action="store_true",
        help="Scan every transcript regardless of age.",
    )
    p_boot.add_argument(
        "--projects",
        type=str,
        default=str(_default_projects_dir()),
        help="Override the Claude Code projects directory.",
    )
    p_boot.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the cost-confirmation prompt.",
    )
    p_boot.add_argument(
        "--resume",
        dest="resume",
        action="store_true",
        default=True,
        help="Resume from prior bootstrap state (default).",
    )
    p_boot.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="Ignore prior state and start clean.",
    )
    p_boot.add_argument(
        "--model-haiku",
        type=str,
        default="haiku",
        help="Extraction model slug.",
    )
    p_boot.add_argument(
        "--model-sonnet",
        type=str,
        default="sonnet",
        help="Reconciliation model slug.",
    )
    p_boot.set_defaults(func=_cmd_bootstrap)

    # -- knowledge classify/materialize
    p_knowledge = sub.add_parser(
        "knowledge", help="Classify and physically materialize scoped knowledge."
    )
    knowledge_sub = p_knowledge.add_subparsers(
        dest="knowledge_command", required=True
    )
    p_classify = knowledge_sub.add_parser(
        "classify", help="Classify a sealed staging copy with Claude Haiku."
    )
    p_classify.add_argument("--source", required=True)
    p_classify.add_argument("--staging", required=True)
    p_classify.add_argument("--model", choices=["haiku"], required=True)
    p_classify.add_argument("--batch-size", type=int, default=8)
    p_classify.add_argument("--neighbor-limit", type=int, default=8)
    p_classify.add_argument("--parallelism", type=int, default=1)
    p_classify.add_argument("--retry-failed", action="store_true")
    p_classify.set_defaults(func=_cmd_knowledge_classify)

    p_materialize = knowledge_sub.add_parser(
        "materialize", help="Publish classified rows into physical scope stores."
    )
    p_materialize.add_argument("--source", required=True)
    p_materialize.add_argument("--staging", required=True)
    p_materialize.add_argument("--source-sha256", required=True)
    p_materialize.add_argument("--source-snapshot-sha256", required=True)
    p_materialize.add_argument("--staging-sha256", required=True)
    p_materialize.add_argument("--version", default=None)
    p_materialize.set_defaults(func=_cmd_knowledge_materialize)

    # -- vault lifecycle
    p_vault = sub.add_parser(
        "vault", help="Set up and manage user-defined knowledge vaults."
    )
    vault_sub = p_vault.add_subparsers(dest="vault_command", required=True)
    p_vault_setup = vault_sub.add_parser(
        "setup", help="Name the two protected portable vault roles."
    )
    p_vault_setup.add_argument("--guidance-name", required=True)
    p_vault_setup.add_argument("--solutions-name", required=True)
    p_vault_setup.set_defaults(func=_cmd_vault)
    p_vault_list = vault_sub.add_parser("list", help="List vault metadata.")
    p_vault_list.set_defaults(func=_cmd_vault)
    p_vault_add = vault_sub.add_parser("add", help="Add a restricted custom vault.")
    p_vault_add.add_argument("--name", required=True)
    p_vault_add.add_argument("--hint", default="")
    p_vault_add.set_defaults(func=_cmd_vault)
    p_vault_rename = vault_sub.add_parser("rename", help="Rename a vault.")
    p_vault_rename.add_argument("vault_id")
    p_vault_rename.add_argument("--name", required=True)
    p_vault_rename.set_defaults(func=_cmd_vault)
    p_vault_archive = vault_sub.add_parser(
        "archive", help="Remove a custom vault from active use while retaining data."
    )
    p_vault_archive.add_argument("vault_id")
    p_vault_archive.set_defaults(func=_cmd_vault)
    p_vault_restore = vault_sub.add_parser(
        "restore", help="Restore an archived custom vault."
    )
    p_vault_restore.add_argument("vault_id")
    p_vault_restore.set_defaults(func=_cmd_vault)
    p_vault_access = vault_sub.add_parser(
        "access", help="Replace one agent's explicit vault selection."
    )
    p_vault_access.add_argument("agent", choices=list(SUPPORTED_AGENT_TARGETS))
    p_vault_access.add_argument("--vault", dest="vaults", action="append")
    p_vault_access.set_defaults(func=_cmd_vault)
    p_vault_migrate = vault_sub.add_parser(
        "migrate", help="Copy a pre-registry vault layout into opaque vault IDs."
    )
    p_vault_migrate.add_argument(
        "--apply",
        action="store_true",
        help="Apply the migration after reviewing the default dry-run.",
    )
    p_vault_migrate.set_defaults(func=_cmd_vault)

    # -- wire
    p_wire = sub.add_parser(
        "wire", help="Configure or inspect one agent's scoped knowledge wiring."
    )
    p_wire.add_argument("agent", choices=list(SUPPORTED_AGENT_TARGETS))
    p_wire.add_argument(
        "--show", action="store_true", help="Inspect without modifying wiring."
    )
    p_wire.set_defaults(func=_cmd_wire)

    # -- status
    p_status = sub.add_parser("status", help="Print Agam install health.")
    p_status.set_defaults(func=_cmd_status)

    # -- doctor
    p_doc = sub.add_parser(
        "doctor",
        help="Deep diagnostic checks. Use when something feels off.",
    )
    p_doc.set_defaults(func=_cmd_doctor)

    # -- tag-source
    p_tag = sub.add_parser(
        "tag-source",
        help="Backfill source-agent provenance on entities that lack it.",
    )
    p_tag.add_argument(
        "--agent",
        required=True,
        choices=list(SUPPORTED_AGENT_TARGETS),
        help="Agent to attribute untagged entities to.",
    )
    p_tag.set_defaults(func=_cmd_tag_source)

    # -- obsolete
    p_obs = sub.add_parser(
        "obsolete",
        help="Mark a KG entity as no longer current (filtered from recall).",
    )
    p_obs.add_argument("entity", type=str, help="Entity name to obsolete.")
    p_obs.add_argument(
        "--reason",
        type=str,
        default="",
        help="Optional reason recorded as obsolete-reason property.",
    )
    p_obs.set_defaults(func=_cmd_obsolete)

    p_sup = sub.add_parser("supersede", help="Retire an entity in favor of its active successor.")
    p_sup.add_argument("entity")
    p_sup.add_argument("replacement")
    p_sup.add_argument("--reason", default="")
    p_sup.set_defaults(func=_cmd_obsolete)

    # -- repair
    p_rep = sub.add_parser(
        "repair",
        help="SQLite integrity check + VACUUM + REINDEX on the knowledge graph.",
    )
    p_rep.add_argument(
        "--dry-run",
        action="store_true",
        help="Run only the integrity check, skip VACUUM/REINDEX.",
    )
    p_rep.set_defaults(func=_cmd_repair)

    # -- digest
    p_dig = sub.add_parser(
        "digest",
        help="Summary of Agam activity in the last N days (default 1).",
    )
    p_dig.add_argument(
        "--since",
        type=int,
        default=1,
        help="Look back this many days (default 1).",
    )
    p_dig.set_defaults(func=_cmd_digest)

    # -- upgrade
    p_up = sub.add_parser(
        "upgrade",
        help="Replace Agam code, preserve identity files + KG + config.",
    )
    p_up.add_argument(
        "--keep-snapshot",
        action="store_true",
        help="Keep the temporary backup snapshot after upgrade (default: delete on success).",
    )
    p_up.set_defaults(func=_cmd_upgrade)

    # -- uninstall
    p_un = sub.add_parser(
        "uninstall",
        help="Remove Agam scaffolding. Default soft-uninstalls (preserves data).",
    )
    p_un.add_argument(
        "--confirm",
        action="store_true",
        help="Actually run the uninstall (default is dry-run).",
    )
    p_un.add_argument(
        "--purge",
        action="store_true",
        help="Permanently delete data instead of moving to .uninstalled-<ts>/.",
    )
    p_un.add_argument(
        "--target",
        action="append",
        choices=list(SUPPORTED_AGENT_TARGETS),
        default=None,
        help="Agent wiring to remove (repeatable). Omit to auto-detect + prompt.",
    )
    p_un.set_defaults(func=_cmd_uninstall)

    # -- reset
    p_reset = sub.add_parser(
        "reset",
        help="Remove bootstrap scratch state. Does NOT touch identity or KG.",
    )
    p_reset.add_argument(
        "--confirm",
        action="store_true",
        help="Actually delete (default is dry-run).",
    )
    p_reset.set_defaults(func=_cmd_reset)

    # -- tui (and bare `agam` with no args)
    p_tui = sub.add_parser(
        "tui",
        help="Launch the interactive dashboard (default when no subcommand).",
    )
    p_tui.set_defaults(func=_cmd_tui)

    return parser


def _cmd_tui(_args: argparse.Namespace) -> int:
    """Launch the interactive Textual dashboard."""
    from agam.tui import main as tui_main
    return tui_main()


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] == "kg":
        from .graph_cli import graph_command

        return graph_command(arguments[1:])
    if arguments and arguments[0] == "history":
        from .history_cli import main as history_main

        return history_main(arguments[1:])
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        # Bare `agam` with no subcommand -> launch the TUI.
        return _cmd_tui(args)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
