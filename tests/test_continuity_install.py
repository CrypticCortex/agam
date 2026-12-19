import json
import shlex
from pathlib import Path

import pytest

from tests.test_conversations import history


@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_explicit_continuity_wiring_preserves_user_hooks_and_is_idempotent(history, tmp_path, agent):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ("." + agent)
    folder.mkdir(parents=True)
    config_path = folder / ("settings.json" if agent == "claude" else "hooks.json")
    existing = {"custom_setting": "keep", "hooks": {"customEvent": [{"command": "user-owned-hook"}]}}
    config_path.write_text(json.dumps(existing))
    wire(home=home, agent=agent, history_root=history[0])
    first = config_path.read_bytes()
    wire(home=home, agent=agent, history_root=history[0])
    assert config_path.read_bytes() == first
    config = json.loads(first)
    assert config["custom_setting"] == "keep"
    assert config["hooks"]["customEvent"] == existing["hooks"]["customEvent"]
    prompt_event = "beforeSubmitPrompt" if agent == "cursor" else "UserPromptSubmit"
    start_event = "sessionStart" if agent == "cursor" else "SessionStart"
    response_event = "afterAgentResponse" if agent == "cursor" else "Stop"
    for event in (start_event, prompt_event, response_event):
        assert event in config["hooks"]
        assert "--agent " + agent in json.dumps(config["hooks"][event])
        assert "--history-root" in json.dumps(config["hooks"][event])
    assert list(folder.glob("*.bak-*")), "existing wiring must retain a backup"


def test_missing_policy_does_not_install_capture(tmp_path):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    with pytest.raises(ValueError, match="policy"):
        wire(home=home, agent="codex", history_root=tmp_path / "missing")
    assert not home.exists()


def test_symlink_configuration_is_rejected_before_copy(history, tmp_path):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ".claude"
    folder.mkdir(parents=True)
    target = tmp_path / "outside.json"
    target.write_text('{}')
    (folder / "settings.json").symlink_to(target)
    with pytest.raises(OSError):
        wire(home=home, agent="claude", history_root=history[0])
    assert target.read_text() == '{}'
    assert not (folder / "hooks").exists()
