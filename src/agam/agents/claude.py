"""Install Claude Code's hooks, tools and shared data paths together."""

from __future__ import annotations

from pathlib import Path

from . import _copy
from .base import AgentTarget

CLAUDE_HOOK_FILES = [
    "graph_recall.py",
    "session_close.py",
    "lesson_activate.py",
    "lesson_activate_post.py",
    *_copy.WATCHDOG_HOOKS,
]


class ClaudeAgent(AgentTarget):
    name = "claude"
    config_file = "settings.json"

    def install(self, home: Path) -> None:
        claude_dir = home / ".claude"
        hooks_dir = claude_dir / "hooks"
        tools_dir = claude_dir / "tools" / "agam"

        _copy.copy_hooks(CLAUDE_HOOK_FILES, hooks_dir)
        _copy.copy_tools_tree(tools_dir)

        from agam.settings_merger import merge_hooks_into_settings

        # Pin all paths with the hook registrations in a single atomic write.
        agam_home = home / ".agam"
        merge_hooks_into_settings(
            self.hook_config_path(home),
            hooks_dir,
            env={
                "AGAM_DATA_HOME": str(agam_home),
                "AGAM_HOME": str(agam_home),
                "AGAM_RECALL_AGENT": "claude",
                "AGAM_KG_PATH": str(agam_home / "knowledge" / "graph.db"),
            },
        )
