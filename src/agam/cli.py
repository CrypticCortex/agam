"""Dispatch Agam commands, including the interactive `agam tui` dashboard."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .cli_common import (
    SUPPORTED_AGENT_TARGETS, _choose_targets, _dedupe_targets, _format_size, _home, _target_hint,
)
from .diagnostics import _cmd_doctor
from .graph_cli import _cmd_digest, _cmd_obsolete, _cmd_repair, _cmd_tag_source
from .uninstall import _cmd_uninstall
from .vault_cli import _cmd_knowledge_classify, _cmd_knowledge_materialize, _cmd_vault, _cmd_wire, _wire_report


def _load_answers_yaml(path: Path) -> dict[str, Any]:
    """Load a mapping of non-interactive installation answers."""
    import yaml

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

    if answers is None and sys.stdin.isatty():
        print("[agam init] detected agents:")
        for agent in detected_agents:
            print(f"  - {agent.name}: {agent.detect_evidence(home)}")
        if len(detected) > 1:
            try:
                return _choose_targets(detected, installing=True)
            except Exception:  # noqa: BLE001 -- terminal cannot show the prompt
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
    from agam import installer

    if args.force:
        print("[agam init] --force is ignored. Existing identity and graph are preserved.", file=sys.stderr)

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

    print(f"[agam init] shared data home: {result.agam_home}")
    if result.targets:
        print(f"[agam init] wired agents: {', '.join(result.targets)}")
    if result.migration_status == "migrated":
        print(f"[agam init] migrated legacy ~/.claude data into {result.agam_home}")

    if result.wrote_plist:
        _launchctl_bootstrap(result.home / "Library" / "LaunchAgents")
    if result.wrote_systemd:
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

    if result.wrote_ui:
        from agam.web import service as ui_service

        try:
            ui_service.enable(result.home)
            print(f"[agam init] web UI running at {ui_service.url()}")
            print("  Open it: uv run agam ui")
        except OSError as exc:
            print(
                f"[agam init] WARNING: could not start the web UI ({exc}).\n"
                "  Find the cause: uv run agam doctor",
                file=sys.stderr,
            )

    if result.answers.bootstrap_now:
        print("[agam init] you opted in to bootstrap. Running it now...")
        bootstrap_args = argparse.Namespace(
            projects=str(result.answers.projects_dir),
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

    return 0


def _launchctl_bootstrap(launch_agents: Path) -> None:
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
    plist_path = launch_agents / "com.agam.watchdog.plist"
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
    if "already" in err.lower():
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


def _prompt_yes_no(question: str) -> bool:
    """``input()``-based y/N prompt. Defaults to 'no' on anything but y/yes."""
    try:
        answer = input(question).strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    from agam import bootstrap
    from .graph_cli import _kg_path, _operator_allowed
    from .tools.knowledge_graph import write_graph

    if not _operator_allowed():
        return 1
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
            days=days,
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

    # Model output may omit optional fields or name an endpoint without
    # emitting a matching entity. Exports, by contrast, require explicit rows.
    entities = [
        {"name": row["name"], "type": row.get("type") or "concept",
         "description": row.get("description") or ""}
        for row in result.get("entities") or [] if row.get("name")
    ]
    relationships = [
        {key: row[key] for key in ("source", "target", "relation")}
        for row in result.get("relationships") or []
        if row.get("source") and row.get("target") and row.get("relation")
    ]
    ent_written, rel_written, _ = write_graph(
        _kg_path(), entities, relationships, create_endpoints=True
    )
    print(
        f"[agam bootstrap] done: {ent_written} entities, "
        f"{rel_written} relationships persisted to KG."
    )
    return 0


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
    state = bootstrap._default_state_path()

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
    """Refresh a legacy Claude-only installation while preserving its data."""
    import sqlite3
    import tempfile
    from contextlib import closing

    from agam import installer

    paths = installer.InstallPaths.for_home(_home().resolve())
    config = paths.agam / "config.yaml"
    if not config.is_file():
        print("[agam upgrade] no legacy config.yaml found. Run `agam init`.", file=sys.stderr)
        return 1

    snapshot = Path(tempfile.mkdtemp(prefix=".agam-upgrade-snap-"))
    try:
        for name in ("AGAM.md", "THISAI.md", "MUGAM.md", "SUVADU.md", "config.yaml"):
            source = paths.agam / name
            if source.is_file():
                shutil.copy2(source, snapshot / name)
        # SQLite backup includes committed changes still in the write-ahead log.
        graph = paths.knowledge / "graph.db"
        if graph.is_file():
            with (
                closing(sqlite3.connect(graph.as_uri() + "?mode=ro", uri=True)) as db,
                closing(sqlite3.connect(snapshot / graph.name)) as backup,
            ):
                db.backup(backup)

        installer.refresh_legacy(paths, installer.Answers.from_dict(_load_answers_yaml(config)))
    except (Exception, SystemExit) as exc:
        print(
            f"[agam upgrade] failed: {exc}\n"
            f"[agam upgrade] snapshot of your data is at {snapshot}.",
            file=sys.stderr,
        )
        return 1

    if args.keep_snapshot:
        print(f"[agam upgrade] kept snapshot at {snapshot}")
    else:
        shutil.rmtree(snapshot)
    print("[agam upgrade] done. Run `agam doctor` to verify.")
    return 0

# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------


def _cmd_reset(args: argparse.Namespace) -> int:
    from agam import bootstrap

    targets = [bootstrap._default_state_path(), bootstrap._default_candidates_path()]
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
        "init", help="Install shared data and configure agent hooks."
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Accepted for compatibility. Existing identity and graph are preserved.",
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
        choices=SUPPORTED_AGENT_TARGETS,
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
        default=str(_home() / ".claude" / "projects"),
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
    p_vault.set_defaults(func=_cmd_vault)
    vault_sub = p_vault.add_subparsers(dest="vault_command", required=True)
    p_vault_setup = vault_sub.add_parser(
        "setup", help="Name the two protected portable vault roles."
    )
    p_vault_setup.add_argument("--guidance-name", required=True)
    p_vault_setup.add_argument("--solutions-name", required=True)
    vault_sub.add_parser("list", help="List vault metadata.")
    p_vault_add = vault_sub.add_parser("add", help="Add a restricted custom vault.")
    p_vault_add.add_argument("--name", required=True)
    p_vault_add.add_argument("--hint", default="")
    p_vault_rename = vault_sub.add_parser("rename", help="Rename a vault.")
    p_vault_rename.add_argument("vault_id")
    p_vault_rename.add_argument("--name", required=True)
    for command, help_text in (
        ("archive", "Remove a custom vault from active use while retaining data."),
        ("restore", "Restore an archived custom vault."),
    ):
        vault_sub.add_parser(command, help=help_text).add_argument("vault_id")
    p_vault_access = vault_sub.add_parser(
        "access", help="Replace one agent's explicit vault selection."
    )
    p_vault_access.add_argument("agent", choices=SUPPORTED_AGENT_TARGETS)
    p_vault_access.add_argument("--vault", dest="vaults", action="append")
    p_vault_migrate = vault_sub.add_parser(
        "migrate", help="Copy a pre-registry vault layout into opaque vault IDs."
    )
    p_vault_migrate.add_argument(
        "--apply",
        action="store_true",
        help="Apply the migration after reviewing the default dry-run.",
    )

    # -- wire
    p_wire = sub.add_parser(
        "wire", help="Configure or inspect one agent's scoped knowledge wiring."
    )
    p_wire.add_argument("agent", choices=SUPPORTED_AGENT_TARGETS)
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
        choices=SUPPORTED_AGENT_TARGETS,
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
        help="Refresh a legacy Claude-only install. For shared installs, re-run init.",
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
        help="Preview removal. Use --confirm to remove wiring and back up data.",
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
        choices=SUPPORTED_AGENT_TARGETS,
        default=None,
        help="Agent wiring to remove (repeatable). Omit to auto-detect + prompt.",
    )
    p_un.set_defaults(func=_cmd_uninstall)

    # -- reset
    p_reset = sub.add_parser(
        "reset",
        help="Preview bootstrap scratch files. Use --confirm to remove them.",
    )
    p_reset.add_argument(
        "--confirm",
        action="store_true",
        help="Actually delete (default is dry-run).",
    )
    p_reset.set_defaults(func=_cmd_reset)

    # -- ui
    sub.add_parser("ui", help="Open the local web UI in your browser.").set_defaults(
        func=_cmd_ui
    )

    # -- tui
    p_tui = sub.add_parser(
        "tui",
        help="Launch the interactive dashboard.",
    )
    p_tui.set_defaults(func=_cmd_tui)

    return parser


def _cmd_tui(_args: argparse.Namespace) -> int:
    """Launch the interactive Textual dashboard."""
    from agam.tui import main as tui_main
    return tui_main()


def _cmd_ui(_args: argparse.Namespace) -> int:
    """Open the web UI in the browser, already signed in."""
    import webbrowser

    from agam.web import auth, service

    if not service.responding():
        print(
            f"[agam ui] nothing answers at {service.url()}. Run: uv run agam doctor",
            file=sys.stderr,
        )
        return 1
    key = auth.load_key(create=True)
    if key is None:
        print(f"[agam ui] cannot read {auth.key_path()}", file=sys.stderr)
        return 1
    # Browser arguments are visible to other users, so pass the ticket in a private
    # file. Sandboxed Linux browsers cannot open files in hidden folders.
    ticket = auth.make_ticket(key)
    folder = _home() if sys.platform == "linux" else _home() / ".agam"
    handle, name = tempfile.mkstemp(prefix="agam-sign-in-", suffix=".html", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as page:
            page.write(
                '<!doctype html><meta charset="utf-8"><title>Agam</title>'
                f'<script>location.replace("{service.url()}/#ticket={ticket}")</script>'
            )
        if not webbrowser.open(Path(name).as_uri()):
            print("[agam ui] could not open a browser", file=sys.stderr)
            return 1
        for _ in range(120):
            if service.ticket_used(ticket):
                print(f"[agam ui] signed in at {service.url()}")
                return 0
            time.sleep(0.5)
    finally:
        os.unlink(name)
    print("[agam ui] the browser did not sign in within a minute", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] == "kg":
        from .graph_cli import graph_command

        return graph_command(arguments[1:])
    if arguments and arguments[0] == "history":
        from .history_cli import main as history_main

        return history_main(arguments[1:])
    args = _build_parser().parse_args(arguments)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
