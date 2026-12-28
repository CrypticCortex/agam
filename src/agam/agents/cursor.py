"""Install Cursor's workspace rule and session queue hooks with their helpers."""

from __future__ import annotations

from pathlib import Path

from . import _copy
from .base import AgentTarget

CURSOR_HOOK_FILES = ["cursor_stop.py", "cursor_session_end.py"]


class CursorAgent(AgentTarget):
    name = "cursor"
    binaries = ("cursor", "cursor-agent")

    def install(self, home: Path) -> None:
        cursor_dir = home / ".cursor"
        hooks_dir = cursor_dir / "hooks"
        tools_dir = cursor_dir / "tools" / "agam"

        _copy.copy_hooks(CURSOR_HOOK_FILES, hooks_dir)
        _copy.copy_files(
            ["agam_context.py", "cursor_rule.py", "pending_queue.py"],
            _copy.TOOLS, tools_dir, executable=True,
        )

        from agam.cursor_hooks_merger import merge_hooks_into_file

        merge_hooks_into_file(self.hook_config_path(home), hooks_dir)
