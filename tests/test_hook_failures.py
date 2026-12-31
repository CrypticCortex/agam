"""Hook side of failed approaches and repository identity; failures.py itself is replaced by a stub."""

import io
import json
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agam import continuity_install, conversations
from agam.continuity_install import wire
from agam.hooks import conversation_capture

from .test_repo_identity import git, repository


@pytest.fixture
def calls(monkeypatch):
    seen = []
    stub = SimpleNamespace(
        advice=lambda root, **fields: seen.append(("advice", fields)) or "Failed before.",
        observe=lambda root, **fields: seen.append(("observe", fields)),
    )
    monkeypatch.setattr(conversation_capture, "failures", stub)
    return seen


def shell(history, agent, event, **fields):
    payload = dict(hook_event_name=event, session_id="s", prompt_id="p", turn_id="p", cwd=str(history[1]),
                   tool_name="Bash", tool_input={"command": "npm test"})
    payload.update(fields)
    return conversation_capture.handle(payload, agent=agent, root=history[0])


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_command_gets_advice_and_no_decision(history, calls, agent):
    assert shell(history, agent, "PreToolUse") == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "Failed before."}}
    assert calls == [("advice", dict(agent=agent, session_id="s", cwd=str(history[1]), command="npm test"))]


def test_nothing_to_say_or_a_broken_module_leaves_the_command_alone(history, monkeypatch):
    def broken(*args, **fields):
        raise RuntimeError("broken")
    for module in (None, SimpleNamespace(advice=lambda *a, **k: ""), SimpleNamespace(advice=broken, observe=broken)):
        monkeypatch.setattr(conversation_capture, "failures", module)
        assert shell(history, "claude", "PreToolUse") == {}
        if module is None or hasattr(module, "observe"):
            assert shell(history, "claude", "PostToolUseFailure", error="Exit code 1") == {}


def test_failed_command_is_observed_without_its_output(history, calls):
    assert shell(history, "claude", "PostToolUseFailure", error="Exit code 2\npassword=hunter2", is_interrupt=False) == {}
    assert calls == [("observe", dict(agent="claude", session_id="s", turn_id="p", cwd=str(history[1]),
                                      command="npm test", error="Exit code 2"))]


@pytest.mark.parametrize("fields", [
    {"error": "Exit code 130", "is_interrupt": True}, {"error": "spawn failed"}, {"error": None},
    {"error": "Exit code 1", "tool_name": "Edit"}, {"error": "Exit code 1", "tool_input": "npm test"},
])
def test_other_failures_are_not_observed(history, calls, fields):
    assert shell(history, "claude", "PostToolUseFailure", **fields) == {}
    assert calls == []


def test_codex_failures_and_successful_commands_are_not_observed(history, calls):
    assert shell(history, "codex", "PostToolUseFailure", error="Exit code 1") == {}
    assert shell(history, "claude", "PostToolUse", tool_response={}) == {}
    assert calls == []


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUseFailure"])
def test_large_command_gives_no_false_warning(history, calls, monkeypatch, capsys, event):
    payload = dict(hook_event_name=event, session_id="s", prompt_id="p", cwd=str(history[1]), tool_name="Bash",
                   tool_input={"command": "x" * 1_200_000}, error="Exit code 1")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(sys, "argv", ["hook", "--agent", "claude", "--history-root", str(history[0])])
    conversation_capture.main()
    assert "systemMessage" not in json.loads(capsys.readouterr().out)
    assert len(calls) == 1


@pytest.mark.parametrize("agent,prompt,start", [("claude", "UserPromptSubmit", "SessionStart"),
                                                ("cursor", "beforeSubmitPrompt", "sessionStart")])
def test_linked_worktree_shares_history_with_its_main_checkout(history, calls, tmp_path, agent, prompt, start):
    root, project, _ = history
    repository(project)
    linked = tmp_path / "linked"
    git(project, "worktree", "add", "-q", str(linked))
    where = {"workspace_roots": [str(linked)]} if agent == "cursor" else {"cwd": str(linked)}

    def run(event, **fields):
        return conversation_capture.handle(dict(hook_event_name=event, prompt_id="p", generation_id="p", **where, **fields),
                                           agent=agent, root=root)
    run(prompt, session_id="a", conversation_id="a", prompt="We rejected hidden retries.")
    assert conversations.search(root, agent="codex")[0]["source_id"] == "agam"
    assert "hidden retries" in json.dumps(run(start, session_id="b", conversation_id="b"))
    if agent == "claude":
        shell((root, linked), agent, "PreToolUse")
        # Advice needs real checkout bytes. It maps history to the shared source internally.
        assert calls[-1][1]["cwd"] == str(linked)
        # The same relative path in another checkout is another file, so no trace is written.
        for event in ("PreToolUse", "PostToolUse"):
            assert shell((root, linked), agent, event, tool_name="Edit",
                         tool_input={"file_path": str(linked / "src" / "app.py")}) == {}
        patch = {"command": "*** Begin Patch\n*** Update File: src/app.py\n*** End Patch\n"}
        assert shell((root, linked), "codex", "PostToolUse", tool_name="apply_patch", tool_input=patch) == {}
        assert not (root / "authorized" / "shared" / "activity.sqlite").exists()


def installed(history, tmp_path, agent):
    home = tmp_path / "home"
    result = wire(home=home, agent=agent, history_root=history[0])
    config = json.loads((home / ("." + agent) / ("settings.json" if agent == "claude" else "hooks.json")).read_text())
    return home, result, config["hooks"]


def test_wiring_again_over_an_older_install_adds_each_group_once(history, tmp_path):
    for agent, events in (("claude", {"PreToolUse": 2, "PostToolUse": 2, "PostToolUseFailure": 1}),
                          ("codex", {"PreToolUse": 2, "PostToolUse": 1})):
        home, _, hooks = installed(history, tmp_path, agent)
        path = home / ("." + agent) / ("settings.json" if agent == "claude" else "hooks.json")
        # The previous version wired only the edit group and had no failure event.
        hooks["PreToolUse"] = [group for group in hooks["PreToolUse"] if group["matcher"] != "Bash"]
        hooks["PostToolUse"] = [group for group in hooks["PostToolUse"] if group["matcher"] != "Bash"]
        hooks.pop("PostToolUseFailure", None)
        path.write_text(json.dumps({"hooks": hooks}))
        for _ in range(2):
            _, _, hooks = installed(history, tmp_path, agent)
            assert {event: len(hooks.get(event, [])) for event in events} == events
            assert ("PostToolUseFailure" in hooks) == (agent == "claude")
            assert sum(group["matcher"] == "Bash" for group in hooks["PostToolUse"]) == int(agent == "claude")
            assert len(hooks["SessionStart"]) == 1


def test_copied_hook_runs_without_the_package(history, tmp_path):
    """-S hides the installed package, so only the copied modules can be imported."""
    home, _, hooks = installed(history, tmp_path, "claude")
    folder = home / ".claude" / "hooks" / "agam-continuity"
    [group] = [group for group in hooks["PreToolUse"] if group["matcher"] == "Bash"]
    words = shlex.split(group["hooks"][0]["command"])

    def run():
        payload = dict(hook_event_name="PreToolUse", session_id="s", cwd=str(history[1]), tool_name="Bash",
                       tool_input={"command": "npm test"})
        result = subprocess.run([words[0], "-B", "-S", *words[1:]], input=json.dumps(payload), text=True, capture_output=True, check=True)
        assert result.stderr == ""
        return json.loads(result.stdout)
    (folder / "failures.py").unlink(missing_ok=True)
    assert run() == {}
    (folder / "failures.py").write_text("def advice(root, **fields):\n    return 'stub ' + fields['command']\n")
    assert run()["hookSpecificOutput"]["additionalContext"] == "stub npm test"


def test_missing_module_is_an_error_before_anything_is_written(history, tmp_path, monkeypatch):
    monkeypatch.setattr(continuity_install, "_MODULES", [*continuity_install._MODULES, "absent.py"])
    with pytest.raises(FileNotFoundError, match="absent.py"):
        wire(home=tmp_path / "other", agent="claude", history_root=history[0])
    assert not (tmp_path / "other").exists()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_installed_hooks_with_the_real_failures_module(history, tmp_path, capsys, agent):
    """The copied hooks, from a linked worktree: a failure is only observed, a note gives advice once."""
    from .test_work_memory import command as history_command
    root, project, _ = history
    repository(project)
    linked = tmp_path / "linked"
    git(project, "worktree", "add", "-q", str(linked))
    _, _, hooks = installed(history, tmp_path, agent)

    def run(event, session, **fields):
        [group] = [group for group in hooks[event] if group["matcher"] == "Bash"]
        words = shlex.split(group["hooks"][0]["command"])
        payload = dict(hook_event_name=event, session_id=session, prompt_id="p", turn_id="p", cwd=str(linked),
                       tool_name="Bash", tool_input={"command": "npm test --token hunter2hunter2"}, **fields)
        done = subprocess.run([words[0], "-B", "-S", *words[1:]], input=json.dumps(payload), text=True, capture_output=True, check=True)
        assert done.stderr == ""
        return json.loads(done.stdout)

    if agent == "claude":
        for code in ("1", "2", "2"):  # One turn, two different failures and a repeat.
            assert run("PostToolUseFailure", "one", error=f"Exit code {code}\nOUTPUT BODY") == {}
        texts = [item["text"] for item in conversations.search(root, agent="codex", observed=True)]
        assert sorted(text.splitlines()[-1] for text in texts) == ["Exit code: 1", "Exit code: 2"]
        assert "npm test" in texts[0] and "hunter2" not in str(texts) and "OUTPUT BODY" not in str(texts)
    assert run("PreToolUse", "two") == {}
    history_command(history, capsys, "failure", "npm test", "--reason", "port is shared", "--work", "ci", "--command", "npm test")
    output = run("PreToolUse", "two")["hookSpecificOutput"]
    assert set(output) == {"hookEventName", "additionalContext"} and "port is shared" in output["additionalContext"]
    assert run("PreToolUse", "two") == {}
