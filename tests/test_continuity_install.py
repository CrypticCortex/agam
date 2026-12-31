import json
import shlex

import pytest



@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_explicit_continuity_wiring_preserves_user_hooks_and_is_idempotent(history, tmp_path, agent):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ("." + agent)
    folder.mkdir(parents=True)
    config_path = folder / ("settings.json" if agent == "claude" else "hooks.json")
    existing = {"custom_setting": "keep", "hooks": {"customEvent": [{"command": "user-owned-hook"}]}}
    config_path.write_text(json.dumps(existing))
    config_path.chmod(0o644)  # not group-writable whatever the host umask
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


@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_wiring_keeps_configuration_file_mode(history, tmp_path, agent):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ("." + agent)
    folder.mkdir(parents=True)
    config_path = folder / ("settings.json" if agent == "claude" else "hooks.json")
    wire(home=home, agent=agent, history_root=history[0])
    assert config_path.stat().st_mode & 0o022 == 0
    config_path.write_text("{}")
    config_path.chmod(0o640)
    wire(home=home, agent=agent, history_root=history[0])
    assert json.loads(config_path.read_text())["hooks"]
    assert config_path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_rewiring_from_another_interpreter_replaces_the_capture_hook(history, tmp_path, monkeypatch, agent):
    import sys
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ("." + agent)
    folder.mkdir(parents=True)
    config_path = folder / ("settings.json" if agent == "claude" else "hooks.json")
    events = ("sessionStart", "beforeSubmitPrompt", "afterAgentResponse") if agent == "cursor" else ("SessionStart", "UserPromptSubmit", "Stop")
    standard = "python3 " + str(folder / "hooks" / "session_start.py")
    def entry(command):
        return {"command": command} if agent == "cursor" else {"hooks": [{"type": "command", "command": command}]}
    config_path.write_text(json.dumps({"hooks": {event: [entry("user-owned-hook"), entry(standard)] for event in events}}))
    config_path.chmod(0o644)  # not group-writable whatever the host umask
    monkeypatch.setattr(sys, "executable", "/first/python")
    wire(home=home, agent=agent, history_root=history[0])
    config = json.loads(config_path.read_text())
    if agent != "cursor":
        # A user may have regrouped the capture hook next to one of their own.
        for event in events:
            capture_hook = config["hooks"][event].pop()["hooks"][0]
            config["hooks"][event][0]["hooks"].append(capture_hook)
        config_path.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "executable", "/second/python")
    wire(home=home, agent=agent, history_root=history[0])
    second = config_path.read_bytes()
    wire(home=home, agent=agent, history_root=history[0])
    assert config_path.read_bytes() == second
    config = json.loads(second)
    for event in events:
        commands = [block["command"] for block in config["hooks"][event]] if agent == "cursor" else [
            handler["command"] for block in config["hooks"][event] for handler in block["hooks"]]
        continuity = [command for command in commands if "agam-continuity/conversation_capture.py" in command]
        assert len(continuity) == 1, commands
        assert continuity[0].startswith("/second/python ")
        assert [command for command in commands if command not in continuity] == ["user-owned-hook", standard]


def test_fresh_wire_under_group_writable_umask_can_be_wired_again(tmp_path):
    import os

    from agam.continuity_install import wire

    history = tmp_path / "history"
    history.mkdir()
    (history / "config.json").write_text(json.dumps({
        "version": 1,
        "sources": {"proj": {"root": str(tmp_path / "proj"), "writers": ["claude"]}},
        "profiles": {"p": {"sources": ["proj"], "readers": ["claude"]}},
        "agents": {"claude": {"capture": True, "recall": True, "profile": "p"}},
    }))
    os.chmod(history / "config.json", 0o644)
    previous = os.umask(0o002)
    try:
        wire(home=tmp_path, agent="claude", history_root=history)
        settings = tmp_path / ".claude" / "settings.json"
        assert settings.stat().st_mode & 0o022 == 0
        assert wire(home=tmp_path, agent="claude", history_root=history)["configured"] is True
    finally:
        os.umask(previous)


def test_user_commands_mentioning_the_capture_script_are_not_treated_as_stale(history, tmp_path):
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ".claude"
    folder.mkdir(parents=True)
    script = str(folder / "hooks" / "agam-continuity" / "conversation_capture.py")
    wrapper = "logwrap " + script + " --agent claude --history-root " + str(history[0])
    unparsable = "python3 -I '" + script
    stale = "/old/python -I " + script + " --agent claude --history-root " + str(history[0])
    def entry(command):
        return {"hooks": [{"type": "command", "command": command}]}
    (folder / "settings.json").write_text(json.dumps({"hooks": {"Stop": [entry(wrapper), entry(unparsable), entry(stale)]}}))
    (folder / "settings.json").chmod(0o644)  # not group-writable whatever the host umask
    wire(home=home, agent="claude", history_root=history[0])
    commands = [handler["command"] for block in json.loads((folder / "settings.json").read_text())["hooks"]["Stop"] for handler in block["hooks"]]
    assert wrapper in commands and unparsable in commands
    assert stale not in commands
    assert len(commands) == 3


def test_wire_accepts_an_existing_group_writable_settings_file(tmp_path):
    """The user's own settings file is not policy; umask 002 makes it 0664."""
    import os

    from agam.continuity_install import wire

    history = tmp_path / "history"
    history.mkdir()
    (history / "config.json").write_text(json.dumps({
        "version": 1,
        "sources": {"proj": {"root": str(tmp_path / "proj"), "writers": ["claude"]}},
        "profiles": {"p": {"sources": ["proj"], "readers": ["claude"]}},
        "agents": {"claude": {"capture": True, "recall": True, "profile": "p"}},
    }))
    os.chmod(history / "config.json", 0o644)
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    user_hook = {"hooks": [{"type": "command", "command": "echo mine"}], "matcher": ""}
    settings.write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [user_hook]}}))
    os.chmod(settings, 0o664)

    assert wire(home=tmp_path, agent="claude", history_root=history)["configured"] is True

    merged = json.loads(settings.read_text())
    assert merged["theme"] == "dark"
    assert user_hook in merged["hooks"]["Stop"]
    assert settings.stat().st_mode & 0o777 == 0o664


def test_rewiring_replaces_only_this_agents_capture_hook(history, tmp_path):
    import sys
    from agam.continuity_install import wire
    home = tmp_path / "home"
    folder = home / ".claude"
    folder.mkdir(parents=True)
    other_root = tmp_path / "other-history"
    claude_script = str(folder / "hooks" / "agam-continuity" / "conversation_capture.py")
    codex_script = str(home / ".codex" / "hooks" / "agam-continuity" / "conversation_capture.py")
    codex_hook = shlex.join([sys.executable, "-I", codex_script, "--agent", "codex", "--history-root", str(history[0])])
    old_root_hook = shlex.join([sys.executable, "-I", claude_script, "--agent", "claude", "--history-root", str(other_root)])
    def entry(command):
        return {"hooks": [{"type": "command", "command": command}]}
    (folder / "settings.json").write_text(json.dumps({"hooks": {"Stop": [entry(codex_hook), entry(old_root_hook)]}}))
    (folder / "settings.json").chmod(0o644)  # not group-writable whatever the host umask
    wire(home=home, agent="claude", history_root=history[0])
    commands = [handler["command"] for block in json.loads((folder / "settings.json").read_text())["hooks"]["Stop"]
                for handler in block["hooks"]]
    assert codex_hook in commands, "another agent's capture hook must be kept"
    assert old_root_hook not in commands, "this agent's hook for an earlier history root is replaced"
    assert [shlex.split(command)[4] for command in commands] == ["codex", "claude"]
    assert shlex.split(commands[1])[6] == str(history[0])


@pytest.mark.parametrize("agent", ["claude", "codex", "cursor"])
def test_uninstall_history_hooks_requires_opt_in_and_confirmation(history, tmp_path, monkeypatch, capsys, agent):
    from agam import cli
    from agam.continuity_install import wire

    home = tmp_path / "home with spaces"
    monkeypatch.setenv("HOME", str(home))
    folder = home / ("." + agent)
    folder.mkdir(parents=True)
    config = folder / ("settings.json" if agent == "claude" else "hooks.json")
    config.write_text(json.dumps({"custom": 42, "hooks": {"event": [{"command": "keep"}]}}))
    wire(home=home, agent=agent, history_root=history[0])
    script = folder / "hooks" / "agam-continuity" / "conversation_capture.py"
    original = config.read_bytes()
    policy = (history[0] / "config.json").read_bytes()
    # A continuity-only installation cannot own an unrelated shared data root.
    shared = home / ".agam"
    shared.mkdir()
    assert cli.main(["uninstall", "--confirm"]) == 0
    assert config.read_bytes() == original and script.is_file()
    args = ["uninstall", "--include-history-hooks"]
    assert cli.main(args) == 0
    assert "remove history hooks" in capsys.readouterr().out
    assert config.read_bytes() == original and script.is_file()
    assert cli.main([*args, "--confirm"]) == 0
    result = json.loads(config.read_text())
    assert result["hooks"] == {"event": [{"command": "keep"}]} and result["custom"] == 42
    assert not script.exists() and shared.exists()
    assert (history[0] / "config.json").read_bytes() == policy
    assert cli.main([*args, "--confirm"]) == 0


def test_history_uninstall_preserves_other_agents_and_custom_commands(history, tmp_path, monkeypatch):
    from agam import cli
    from agam.continuity_install import wire

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    for agent in ("claude", "codex"):
        wire(home=home, agent=agent, history_root=history[0])
    other = home / ".codex" / "hooks.json"
    before = other.read_bytes()
    config = home / ".claude" / "settings.json"
    data = json.loads(config.read_text())
    handlers = data["hooks"]["Stop"][0]["hooks"]
    extra = handlers[0]["command"] + " && echo custom"
    handlers.append({"type": "command", "command": extra})
    config.write_text(json.dumps(data))
    assert cli.main(["uninstall", "--include-history-hooks", "--target", "claude", "--confirm"]) == 0
    expected = {**data["hooks"]["Stop"][0], "hooks": handlers[1:]}
    assert json.loads(config.read_text())["hooks"] == {"Stop": [expected]}
    assert (config.parent / "hooks/agam-continuity/conversation_capture.py").is_file()
    assert other.read_bytes() == before


def test_history_uninstall_preserves_modified_copies_and_custom_files(history, tmp_path, monkeypatch):
    from agam import cli
    from agam.continuity_install import wire

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    wire(home=home, agent="claude", history_root=history[0])
    folder = home / ".claude/hooks/agam-continuity"
    for name in ("conversation_capture.py", "private.py"):
        (folder / name).write_text("# customized")
    assert cli.main(["uninstall", "--include-history-hooks", "--confirm"]) == 0
    assert not json.loads((home / ".claude/settings.json").read_text())["hooks"]
    for name in ("conversation_capture.py", "private.py"):
        assert (folder / name).read_text() == "# customized"
