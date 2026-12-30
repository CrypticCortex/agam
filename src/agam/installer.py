#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["questionary>=2", "pyyaml>=6"]
# ///

"""Install shared Agam data and the selected agent integrations.

run_install powers agam init. It migrates legacy data, preserves the graph
and identity, refreshes scripts and writes platform scheduler files.
Direct invocations of this script use the older Claude-only layout.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import yaml

# The legacy PEP 723 entry point can also run directly from a source checkout.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


PLATFORMS = ("mac", "linux", "other")
CONTAINER_MODES = ("none", "docker", "devcontainer", "auto")


@dataclass
class Answers:
    name: str
    primary_goal: str
    projects_dir: str
    platform: str
    container_mode: str
    bootstrap_now: bool

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Answers":
        # Accept both snake_case and dash-case keys for convenience.
        def pick(*keys: str) -> Any:
            for k in keys:
                if k in data:
                    return data[k]
            raise KeyError(f"missing required answer: {keys[0]}")

        platform = pick("platform")
        if platform not in PLATFORMS:
            raise ValueError(f"platform must be one of {PLATFORMS}, got {platform!r}")
        # Old configs specify a container mode. The watchdog now detects it.
        container_mode = data.get("container_mode", data.get("container-mode", "auto"))
        if container_mode not in CONTAINER_MODES:
            raise ValueError(
                f"container_mode must be one of {CONTAINER_MODES}, got {container_mode!r}"
            )

        return cls(
            name=str(pick("name")).strip(),
            primary_goal=str(pick("primary_goal", "primary-goal")).strip(),
            projects_dir=str(pick("projects_dir", "projects-dir")).strip(),
            platform=platform,
            container_mode=container_mode,
            bootstrap_now=bool(pick("bootstrap_now", "bootstrap-now")),
        )

    def to_yaml_mapping(self) -> dict[str, Any]:
        return {key.replace("_", "-"): value for key, value in asdict(self).items()}


# ---------------------------------------------------------------------------
# Resource finding
# ---------------------------------------------------------------------------


def _find_resource(relpath: str) -> Path:
    """Locate a template/prompt/schema file shipped with the repo.

    Tries installed-package layout first (``src/agam/<relpath>``) via
    ``__file__``, then falls back to repo-root layout (``<root>/<relpath>``)
    for development checkouts where templates/prompts/knowledge live at
    the top level instead of inside the package.

    The wheel includes an explicit list of resources in pyproject.toml.
    """
    here = Path(__file__).resolve().parent  # src/agam/
    # Installed package layout.
    pkg_candidate = here / relpath
    if pkg_candidate.exists():
        return pkg_candidate
    # Source checkout layout.
    root_candidate = here.parent.parent / relpath
    if here.parent.name == "src" and root_candidate.exists():
        return root_candidate
    raise FileNotFoundError(
        f"installer resource not found: {relpath} "
        f"(looked in {pkg_candidate} and {root_candidate})"
    )


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@dataclass
class InstallPaths:
    home: Path
    claude: Path
    agam: Path
    hooks: Path
    tools: Path
    knowledge: Path
    launch_agents: Path

    @classmethod
    def for_home(cls, home: Path) -> "InstallPaths":
        claude = home / ".claude"
        return cls(
            home=home,
            claude=claude,
            agam=claude / "agam",
            hooks=claude / "hooks",
            tools=claude / "tools" / "agam",
            knowledge=claude / "knowledge",
            launch_agents=home / "Library" / "LaunchAgents",
        )


# ---------------------------------------------------------------------------
# Interactive prompts (only used when answers=None)
# ---------------------------------------------------------------------------


def _prompt_answers(home: Path) -> Answers:  # pragma: no cover - interactive
    import questionary

    name = questionary.text("Your name?").ask()
    primary_goal = questionary.text("Your primary goal right now (one line)?").ask()
    projects_dir = questionary.path(
        "Where do your projects live?",
        default=str(home / "coding"),
    ).ask()
    default_platform = {"darwin": "mac", "linux": "linux"}.get(sys.platform, "other")
    platform = questionary.select(
        "Platform?", choices=list(PLATFORMS), default=default_platform
    ).ask()
    bootstrap_now = questionary.confirm(
        "Scan JSONL transcripts under the projects directory to seed the graph now?",
        default=False,
    ).ask()

    if any(
        v is None for v in (name, primary_goal, projects_dir, platform, bootstrap_now)
    ):
        raise SystemExit("installer cancelled")

    # Container vs host is auto-detected by the Invoker cascade at run time.
    # We probe here just to surface what was found so the user knows what to
    # expect; the result is informational, not stored as a hard choice.
    try:
        from agam.invoker import probe_all

        results = probe_all()
        print("\n[installer] Detected claude invokers:")
        for inv, res in results:
            mark = "ok" if res.ok else "no"
            print(f"  {mark:3} {inv.name:18} {res.detail}")
        if not any(r.ok for _, r in results):
            print(
                "\n[installer] WARNING: no claude invoker is healthy. "
                "Install Claude Code on host or start a claude-code container, "
                "then run `agam doctor` to verify.\n"
            )
    except Exception:  # noqa: BLE001 -- probe is best-effort, not blocking
        pass

    return Answers(
        name=name.strip(),
        primary_goal=primary_goal.strip(),
        projects_dir=projects_dir.strip(),
        platform=platform,
        container_mode="auto",
        bootstrap_now=bool(bootstrap_now),
    )


def _resolve_answers(answers: dict[str, Any] | Answers | None, home: Path) -> Answers:
    if answers is None:
        return _prompt_answers(home)
    return answers if isinstance(answers, Answers) else Answers.from_dict(answers)


def _check_existing_agam(paths: InstallPaths, *, force: bool) -> Path | None:
    """Return the backup path that was created, or None.

    Raises SystemExit if the agam dir exists and force is False.
    """
    if not paths.agam.exists() or (
        paths.agam.is_dir() and not any(paths.agam.iterdir())
    ):
        return None
    if not force:
        raise SystemExit(
            f"refusing to overwrite existing {paths.agam}. "
            f"Re-run with --force to back up and reinstall."
        )
    backup = paths.claude / f"agam.backup-{datetime.now():%Y%m%d-%H%M%S}"
    shutil.move(str(paths.agam), str(backup))
    return backup


def _write_config(directory: Path, answers: Answers) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(
        answers.to_yaml_mapping(), sort_keys=False, allow_unicode=True
    )
    (directory / "config.yaml").write_text(text, encoding="utf-8")


def _write_identity_files(directory: Path) -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    for name in ("AGAM.md.template", "THISAI.md.template", "MUGAM.md.template"):
        dst = directory / name.removesuffix(".template")
        if dst.exists() or dst.is_symlink():
            continue
        text = _find_resource(f"templates/{name}").read_text(encoding="utf-8")
        text = text.replace("Last updated: YYYY-MM-DD", f"Last updated: {today}")
        dst.write_text(text, encoding="utf-8")


def _write_prompts(staging_prompts: Path) -> None:
    staging_prompts.mkdir(parents=True, exist_ok=True)
    for name in ("work-log.txt", "agam-sync.txt"):
        src = _find_resource(f"prompts/{name}")
        (staging_prompts / name).write_text(
            src.read_text(encoding="utf-8"), encoding="utf-8"
        )


def _create_kg(staging_knowledge: Path) -> None:
    staging_knowledge.mkdir(parents=True, exist_ok=True)
    schema = _find_resource("knowledge/graph-schema.sql").read_text(encoding="utf-8")
    db_path = staging_knowledge / "graph.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(schema)
        conn.commit()
    finally:
        conn.close()


def _write_scope_policy(agam_home: Path) -> None:
    """Create content-free vault metadata once, without activating stores."""
    from agam.vault_migration import migrate_fixed_layout
    from agam.vault_registry import initialize_registry

    scopes = agam_home / "knowledge" / "scopes"
    scopes.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(scopes, 0o700)
    if (scopes / "active.json").exists() or (scopes / "active.json").is_symlink():
        migrate_fixed_layout(scopes, apply=True)
    agents = ("codex", "claude", "cursor")
    initialize_registry(
        scopes / "registry.json",
        guidance_name="Guidance",
        solutions_name="Solutions",
        agents=agents,
    )
    config = scopes / "config.json"
    if config.exists() or config.is_symlink():
        return
    policy = {
        "agents": {
            agent: {"recall": True, "boot-injection": False, "capture": False}
            for agent in agents
        }
    }
    descriptor = os.open(
        config,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(policy, handle, indent=2, ensure_ascii=True)
        handle.write("\n")


def _write_launchd_plist(
    destination: Path,
    *,
    home: Path,
    agam_home: Path,
    runtime: Path,
    llm_cli_pin: str = "",
    llm_cli_path: str = "",
) -> None:
    """Render one template for both shared and legacy Claude layouts."""
    values = {
        "HOME": home,
        "AGAM_HOME": agam_home,
        "AGAM_HOOKS_DIR": runtime / "hooks",
        "AGAM_TOOLS_DIR": runtime / "tools" / "agam",
        "AGAM_KG_PATH": runtime / "knowledge" / "graph.db",
        "AGAM_GRAPH_ONLY": "0",
        "AGAM_LLM_CLI_PIN": llm_cli_pin,
        "AGAM_LLM_CLI_PATH": llm_cli_path,
    }
    template = _find_resource("templates/com.agam.watchdog.plist.template")
    text = template.read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", xml_escape(str(value)))
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "com.agam.watchdog.plist").write_text(text, encoding="utf-8")


@dataclass
class InstallResult:
    paths: InstallPaths
    answers: Answers
    backup: Path | None = None
    wrote_plist: bool = False


def _write_legacy_runtime(
    destination: InstallPaths, live: InstallPaths, write_plist: bool
) -> None:
    """Write bundled files, using live paths even when staging a fresh install."""
    from agam.agents import _copy
    from agam.agents.claude import CLAUDE_HOOK_FILES

    _write_prompts(destination.agam / "prompts")
    _copy.copy_hooks(CLAUDE_HOOK_FILES, destination.hooks)
    _copy.copy_tools_tree(destination.tools)
    if write_plist:
        _write_launchd_plist(
            destination.launch_agents,
            home=live.home,
            agam_home=live.agam,
            runtime=live.claude,
        )


def _register_legacy(paths: InstallPaths, answers: Answers) -> None:
    from agam.settings_merger import merge_hooks_into_settings

    merge_hooks_into_settings(
        paths.claude / "settings.json",
        paths.hooks,
        env={"AGAM_USER_ENTITY": answers.name.strip() or "User"},
    )


def refresh_legacy(paths: InstallPaths, answers: Answers) -> None:
    """Refresh code in place, keeping the graph, journal and user files live."""
    _write_legacy_runtime(paths, paths, answers.platform == "mac")
    _write_identity_files(paths.agam)
    if not (paths.knowledge / "graph.db").exists():
        _create_kg(paths.knowledge)
    _register_legacy(paths, answers)


def run_wizard(
    answers: dict[str, Any] | Answers | None = None,
    *,
    force: bool = False,
    home: Path | None = None,
    write_plist: bool | None = None,
) -> InstallResult:
    """Stage a Claude-only installation, backing up its identity when forced."""
    home = (home or Path(os.environ["HOME"])).resolve()
    paths = InstallPaths.for_home(home)

    resolved = _resolve_answers(answers, home)

    backup = _check_existing_agam(paths, force=force)

    if write_plist is None:
        write_plist = resolved.platform == "mac"

    paths.claude.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".agam-stage-", dir=paths.claude) as temp:
        stage = InstallPaths.for_home(Path(temp))
        _write_config(stage.agam, resolved)
        _write_identity_files(stage.agam)
        _write_legacy_runtime(stage, paths, write_plist)
        if not (paths.knowledge / "graph.db").exists():
            _create_kg(stage.knowledge)

        # Other tools also use these directories. Replace only our staged files.
        stage.agam.replace(paths.agam)
        for folder in ("hooks", "tools", "knowledge", "launch_agents"):
            source = getattr(stage, folder)
            if source.exists():
                destination = getattr(paths, folder)
                destination.mkdir(parents=True, exist_ok=True)
                for item in source.iterdir():
                    item.replace(destination / item.name)

    try:
        _register_legacy(paths, resolved)
    except Exception as exc:
        print(
            f"[installer] settings.json merge failed: {exc}. Register hooks manually.",
            file=sys.stderr,
        )

    return InstallResult(paths, resolved, backup=backup, wrote_plist=write_plist)


# ---------------------------------------------------------------------------
# Neutral-home multi-agent orchestrator
# ---------------------------------------------------------------------------


_WATCHDOG_TARGET_CLI = {
    "claude": "claude",
    "cursor": "cursor-agent",
    "codex": "codex",
}
_WATCHDOG_CLI_PREFERENCE = ("claude", "cursor-agent", "codex")


def _absolute_executable(path: str) -> str:
    """Return a resolved absolute executable path or raise ValueError."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise ValueError("AGAM_LLM_CLI_PATH must be an absolute path")
    resolved = candidate.resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError(f"AGAM_LLM_CLI_PATH is not executable: {candidate}")
    return str(resolved)


def _resolve_watchdog_llm_cli(targets: list[str]) -> tuple[str, str]:
    """Choose the host enrichment CLI and persist its absolute executable.

    Explicit AGAM_LLM_CLI_PIN/AGAM_LLM_CLI_PATH values win. Otherwise selected
    agent targets are considered in the watchdog's historical preference order.
    A single selected target remains pinned even when its executable is not
    currently discoverable, allowing launchd's PATH probe to find it later.
    """
    supported = set(_WATCHDOG_CLI_PREFERENCE)
    explicit_pin = os.environ.get("AGAM_LLM_CLI_PIN", "").strip()
    explicit_path = os.environ.get("AGAM_LLM_CLI_PATH", "").strip()

    if explicit_pin and explicit_pin not in supported:
        raise ValueError("AGAM_LLM_CLI_PIN must be claude, cursor-agent, or codex")

    if explicit_path:
        cli_path = _absolute_executable(explicit_path)
        cli_name = explicit_pin or Path(cli_path).name
        if cli_name not in supported:
            raise ValueError(
                "cannot infer CLI from AGAM_LLM_CLI_PATH; set "
                "AGAM_LLM_CLI_PIN to claude, cursor-agent, or codex"
            )
        return cli_name, cli_path

    if explicit_pin:
        found = shutil.which(explicit_pin)
        return explicit_pin, _absolute_executable(found) if found else ""

    selected = {
        cli
        for target in targets
        if (cli := _WATCHDOG_TARGET_CLI.get(target)) is not None
    }
    candidates = [cli for cli in _WATCHDOG_CLI_PREFERENCE if cli in selected]
    for cli in candidates:
        found = shutil.which(cli)
        if found:
            return cli, _absolute_executable(found)
    if len(candidates) == 1:
        return candidates[0], ""
    return "", ""


@dataclass
class MultiInstallResult:
    home: Path
    agam_home: Path
    answers: Answers
    targets: list[str]
    migration_status: str
    wrote_plist: bool = False
    wrote_systemd: bool = False
    wrote_ui: bool = False


def run_install(
    answers: dict[str, Any] | Answers | None,
    *,
    targets: list[str],
    home: Path | None = None,
    write_plist: bool | None = None,
) -> MultiInstallResult:
    """Install agam for one or more agents around a shared ~/.agam data home.

    Steps:
      1. Migrate legacy ~/.claude data into ~/.agam (copy-only, reversible).
      2. Write shared data into ~/.agam: config (always), identity files + KG
         (only if absent, so migrated/edited data is preserved), prompts.
      3. Install a shared hooks/tools copy under ~/.agam for the watchdog.
      4. Install per-agent wiring for each selected target.
      5. Render launchd or systemd files. The CLI activates the scheduler.

    By default use the selected platform. An explicit write_plist retains
    the legacy override: True forces launchd, False skips scheduling.

    ``targets`` is a list of agent names ("claude", "cursor", "codex").
    """
    from agam.agents import TARGETS, _copy
    from agam.migrate import migrate_if_needed

    home = (home or Path(os.environ["HOME"])).resolve()
    resolved = _resolve_answers(answers, home)

    systemd_files = {}
    if write_plist is None and resolved.platform == "linux":
        from agam import linux_watchdog

        templates = _find_resource(f"templates/{linux_watchdog.SERVICE}").parent
        systemd_files = linux_watchdog.prepare(
            home, templates, *_resolve_watchdog_llm_cli(targets)
        )

    migration_status, _ = migrate_if_needed(home)

    agam_home = home / ".agam"
    agam_home.mkdir(parents=True, exist_ok=True)

    # Config: always reflect the latest wizard answers.
    _write_config(agam_home, resolved)
    # Identity: preserve migrated/edited files; only seed from templates if absent.
    _write_identity_files(agam_home)
    # Prompts: safe to refresh (code templates).
    _write_prompts(agam_home / "prompts")
    # KG: never clobber an existing/migrated graph.
    if not (agam_home / "knowledge" / "graph.db").exists():
        _create_kg(agam_home / "knowledge")
    _write_scope_policy(agam_home)

    # Shared hooks/tools copy for the watchdog.
    _copy.copy_hooks(_copy.WATCHDOG_HOOKS, agam_home / "hooks")
    _copy.copy_tools_tree(agam_home / "tools" / "agam")

    # Provenance backfill: a migrated graph was built entirely by Claude before
    # provenance existed, so attribute its untagged entities to "claude". New
    # writes carry their own source-agent. Idempotent + skips already-tagged.
    if migration_status == "migrated":
        from agam.graph_cli import backfill_source_agent

        backfill_source_agent(agam_home / "knowledge" / "graph.db", "claude")

    installed = [name for name in targets if name in TARGETS]
    for name in installed:
        TARGETS[name]().install(home)

    if write_plist is None:
        write_plist = resolved.platform == "mac"
    if systemd_files:
        linux_watchdog.install(systemd_files)
    if write_plist:
        pin, path = _resolve_watchdog_llm_cli(installed)
        _write_launchd_plist(
            home / "Library" / "LaunchAgents",
            home=home,
            agam_home=agam_home,
            runtime=agam_home,
            llm_cli_pin=pin,
            llm_cli_path=path,
        )

    wrote_ui = False
    if write_plist or systemd_files:
        from agam.web import service as ui_service

        try:
            wrote_ui = ui_service.install(home, resolved.platform) is not None
        except (OSError, ValueError) as exc:
            # The UI is optional: the hooks and the watchdog must still start.
            print(f"[agam init] WARNING: web UI not installed ({exc})", file=sys.stderr)

    return MultiInstallResult(
        home=home,
        agam_home=agam_home,
        answers=resolved,
        targets=installed,
        migration_status=migration_status,
        wrote_plist=write_plist,
        wrote_systemd=bool(systemd_files),
        wrote_ui=wrote_ui,
    )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    import argparse

    parser = argparse.ArgumentParser(
        prog="agam-install",
        description="Install Agam scaffolding into ~/.claude/",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Back up and overwrite an existing ~/.claude/agam/.",
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Override $HOME (for testing).",
    )
    args = parser.parse_args(argv)

    try:
        result = run_wizard(answers=None, force=args.force, home=args.home)
    except Exception as exc:
        print(f"[installer] failed: {exc}", file=sys.stderr)
        return 1

    print(f"[installer] wrote config: {result.paths.agam / 'config.yaml'}")
    print(f"[installer] wrote identity files in: {result.paths.agam}")
    print(f"[installer] wrote hooks in: {result.paths.hooks}")
    print(f"[installer] wrote tools in: {result.paths.tools}")
    print(f"[installer] wrote KG at: {result.paths.knowledge / 'graph.db'}")
    if result.wrote_plist:
        print(
            f"[installer] wrote plist at: "
            f"{result.paths.launch_agents / 'com.agam.watchdog.plist'}"
        )
    if result.backup is not None:
        print(f"[installer] previous agam dir backed up to: {result.backup}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
