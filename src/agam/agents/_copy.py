"""Shared file-copy helpers for agent wiring installs."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parent.parent
TOOLS = _PKG_ROOT / "tools"
WATCHDOG_HOOKS = ["agam_watchdog.sh", "agam_watchdog_inner.py", "graph_update.py"]


def copy_files(
    names: list[str], src_dir: Path, dst_dir: Path, *, executable: bool
) -> None:
    """Copy named files from src_dir to dst_dir; chmod +x when executable."""
    if dst_dir.is_symlink():
        raise OSError("unsafe destination directory")
    dst_dir.mkdir(parents=True, exist_ok=True)
    if not dst_dir.is_dir() or dst_dir.is_symlink():
        raise OSError("unsafe destination directory")
    for name in names:
        src = src_dir / name
        if not src.exists():
            continue
        out = dst_dir / name
        if out.is_symlink() or (out.exists() and not out.is_file()):
            raise OSError("unsafe destination file")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{name}.", suffix=".tmp", dir=dst_dir
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            shutil.copy2(src, temporary, follow_symlinks=False)
            if executable and out.suffix in (".py", ".sh"):
                temporary.chmod(temporary.stat().st_mode | 0o111)
            os.replace(temporary, out)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def copy_hooks(names: list[str], dst_dir: Path) -> None:
    copy_files(names, _PKG_ROOT / "hooks", dst_dir, executable=True)


def copy_tools_tree(dst_dir: Path) -> None:
    from ..tools.knowledge_graph import schema_path

    tools = [
        "agam_context.py", "agam_lint.py", "apply_proposals.py", "graph_receipts.py",
        "graph_fts.py", "graph_sources.py", "knowledge_graph.py", "pending_queue.py", "session_patterns.py",
        "watchdog_monitor.py",
    ]
    copy_files(tools, TOOLS, dst_dir, executable=True)
    schema = schema_path()
    copy_files([schema.name], schema.parent, dst_dir, executable=False)
