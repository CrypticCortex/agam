"""AgentTarget base + detection.

An AgentTarget knows how to detect its agent's presence and install agam's
per-agent wiring (hooks, tools, hook-config registration). Shared data (the
graph, identity, prompts, queue) is NOT an agent concern -- it lives in the
neutral data home and is managed by the installer once, regardless of how many
agents are wired.
"""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from pathlib import Path


class AgentTarget(ABC):
    name: str
    config_file = "hooks.json"
    binaries: tuple[str, ...] = ()

    def hook_config_path(self, home: Path) -> Path:
        return home / f".{self.name}" / self.config_file

    def _evidence(self, home: Path) -> str | None:
        directory = self.hook_config_path(home).parent
        if directory.exists():
            return f"{directory} exists"
        for binary in self.binaries or (self.name,):
            if path := shutil.which(binary):
                return f"{path} on PATH"
        return None

    def is_present(self, home: Path) -> bool:
        return self._evidence(home) is not None

    def detect_evidence(self, home: Path) -> str:
        return self._evidence(home) or "not detected"

    @abstractmethod
    def install(self, home: Path) -> None:
        """Install Agam's wiring into this agent's config tree."""


def detect_agents(home: Path) -> list[AgentTarget]:
    """Suggest installed targets in the same order as the CLI."""
    from . import TARGETS

    home = Path(home)
    agents = (target() for target in TARGETS.values())
    return [agent for agent in agents if agent.is_present(home)]
