"""Scope-bound paired trials are optional, with aggregate-only, read-only reporting."""

import json
import sqlite3

import pytest

from agam import conversations, recall_receipts
from agam.web import data


def record(history, task, condition, result, *, agent="codex", session_id=None, cwd=None, **measures):
    from agam import effectiveness

    root, project, _ = history
    return effectiveness.record(root, agent=agent, cwd=str(cwd or project), session_id=session_id or "private-" + condition,
                                task=task, condition=condition, result=result, **measures)["status"]


def dashboard(history, *, agent="codex", cwd=None):
    from agam import effectiveness

    root, project, _ = history
    return effectiveness.dashboard(root, agent=agent, cwd=str(cwd or project))


def test_matching_requires_explicit_task_and_known_results(history):
    assert record(history, "issue-A-private", "baseline", "failed", tokens=100) == "recorded"
    assert record(history, "issue-B", "memory", "passed", elapsed_ms=10) == "recorded"
    data = dashboard(history)
    assert data["pairs"] == 0 and data["unpaired"] == 2
    assert data["token_delta"] is data["elapsed_ms_delta"] is None
    assert record(history, "issue-A-private", "memory", "passed", tokens=30,
                  avoided_repeats=2, avoided_retries=1, handoff=True) == "recorded"
    assert record(history, "issue-B", "baseline", "passed", tokens=60, elapsed_ms=7) == "recorded"
    assert record(history, "C", "memory", "failed", tokens=0) == "recorded"
    assert record(history, "C", "baseline", "passed", tokens=0) == "recorded"
    assert record(history, "D", "baseline", "unknown") == "recorded"
    assert record(history, "D", "memory", "passed") == "recorded"
    data = dashboard(history)
    assert (data["pairs"], data["known_pairs"], data["unpaired"]) == (4, 3, 0)
    assert (data["baseline_passed"], data["memory_passed"]) == (2, 2)
    assert (data["wins"], data["regressions"]) == (1, 1)
    assert (data["token_pairs"], data["token_delta"]) == (2, -70)
    assert (data["time_pairs"], data["elapsed_ms_delta"]) == (1, 3)
    assert (data["avoided_retries"], data["avoided_repeats"], data["handoffs"]) == (1, 2, 1)
    assert "private" not in json.dumps(data)
    db = history[0] / "receipts/codex.sqlite"
    assert b"private" not in db.read_bytes() and db.stat().st_mode & 0o777 == 0o600


def test_exact_replays_do_not_double_count_or_overwrite(history):
    args = (history, "token-budget", "memory", "passed")
    assert record(*args, tokens=7) == record(*args, tokens=7) == "recorded"
    assert record(*args, tokens=2) == record(*args, tokens=7, session_id="other") == "conflict"
    assert record(history, "token-budget", "memory", "failed") == "conflict"
    record(history, "token-budget", "baseline", "failed", tokens=10)
    summary = dashboard(history)
    assert summary["wins"] == 1 and summary["token_delta"] == -3


def test_reader_project_and_policy_isolation(history, nested):
    one, two = nested / "other", nested / "private"
    assert record(history, "K", "memory", "passed", cwd=one, agent="claude") == "recorded"
    assert record(history, "K", "baseline", "failed", cwd=two, agent="claude") == "recorded"
    assert record(history, "K", "memory", "passed", cwd=two) == "denied"
    assert dashboard(history, cwd=two) == {"status": "denied"}
    assert dashboard(history, cwd=one)["unpaired"] == 0
    assert dashboard(history, cwd=one, agent="claude")["pairs"] == 0
    assert dashboard(history, cwd=two, agent="claude")["unpaired"] == 1
    root, _, config = history
    config["agents"]["cursor"]["capture"] = False
    (root / "config.json").write_text(json.dumps(config))
    assert dashboard(history, cwd=two, agent="claude")["unpaired"] == 0
    config["agents"]["claude"]["recall"] = False
    (root / "config.json").write_text(json.dumps(config))
    assert dashboard(history, cwd=two, agent="claude") == {"status": "denied"}


@pytest.mark.parametrize("bad", [{"tokens": -1}, {"tokens": True}, {"elapsed_ms": 0.1}, {"avoided_retries": -1},
                                 {"avoided_repeats": None}, {"handoff": "true"}, {"tokens": 2**80}])
def test_invalid_measures_do_not_create_storage(history, bad):
    assert record(history, "K", "memory", "passed", **bad) == "invalid"
    assert not (history[0] / "receipts").exists()


def test_web_dashboard_is_read_only_and_requires_all_three_server_settings(history, monkeypatch):
    root, project, _ = history
    for name in ("AGAM_HISTORY_ROOT", "AGAM_HISTORY_AGENT", "AGAM_HISTORY_CWD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(data, "health", lambda params: {"memory": {"state": "graph_missing"}})
    monkeypatch.setattr(data, "_reviews", lambda: [])
    monkeypatch.setattr(data, "_work_log", lambda size: [])
    monkeypatch.setattr(data, "_queued", lambda name: [])
    params = {"agent": "claude", "cwd": str(project), "root": str(root)}
    assert "effectiveness" not in data.home(params)
    monkeypatch.setenv("AGAM_HISTORY_ROOT", str(root))
    monkeypatch.setenv("AGAM_HISTORY_CWD", str(project))
    assert "effectiveness" not in data.home(params)
    monkeypatch.setenv("AGAM_HISTORY_AGENT", "codex")
    assert data.home(params)["effectiveness"]["status"] == "ok"
    assert not (root / "receipts").exists()
    record(history, "not-exposed", "memory", "failed", agent="claude")
    policy = conversations.load_policy(root)
    recall_receipts.record(root, policy, "codex", "agam", "private", "turn", ["hidden-event"])
    path = root / "receipts/codex.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE receipts SET rating='outdated',reason='private-reason'")
    before = path.read_bytes(), path.stat().st_ctime_ns
    report = data.home(params)["effectiveness"]
    assert report["unpaired"] == 0 and report["outdated"] == 1
    assert not any(term in json.dumps(report) for term in ("hidden-event", "not-exposed", "private"))
    assert before == (path.read_bytes(), path.stat().st_ctime_ns)


def test_no_invalid_or_disabled_record_can_create_receipts(history):
    root, _, _ = history
    for task, condition, outcome in [("", "memory", "passed"), ("k", "both", "passed"), ("k", "memory", "maybe")]:
        assert record(history, task, condition, outcome) == "invalid"
    assert record(history, "t", "memory", "passed", session_id="  ") == "invalid"
    assert dashboard(history, cwd="relative") == {"status": "denied"}
    assert record(history, "t", "baseline", "failed", agent="other") == "denied"
    assert not (root / "receipts").exists()


def test_copied_web_package_can_read_dashboard_without_site_packages(history, tmp_path):
    import subprocess
    import sys

    from agam.web import service

    root, project, _ = history
    library = service._copy_package(tmp_path)
    record(history, "K", "memory", "passed", avoided_retries=1, handoff=True)
    record(history, "K", "baseline", "failed", handoff=True)
    result = subprocess.run(
        [sys.executable, "-S", "-c",
         "from agam.effectiveness import dashboard; import sys, json; "
         "print(json.dumps(dashboard(sys.argv[1], agent='codex', cwd=sys.argv[2])))",
         str(root), str(project)],
        env={"PYTHONPATH": str(library)}, cwd=tmp_path, text=True, capture_output=True, check=True, timeout=10,
    )
    summary = json.loads(result.stdout)
    assert summary["wins"] == summary["avoided_retries"] == 1
    assert summary["handoffs"] == summary["baseline_handoffs"] == 1


def test_paired_outcomes_and_dashboard_round_trip_through_cli(history, capsys):
    from agam import cli

    root, project, _ = history
    options = ["--agent", "codex", "--root", str(root), "--cwd", str(project)]
    for condition, result, tokens in [("baseline", "passed", "42"), ("memory", "failed", "52")]:
        assert cli.main(["history", "outcome", result, "--task", "case-1", "--condition", condition,
                         "--tokens", tokens, "--session", condition, *options]) == 0
        assert json.loads(capsys.readouterr().out) == {"status": "recorded"}
    assert cli.main(["history", "dashboard", *options]) == 0
    totals = json.loads(capsys.readouterr().out)
    assert totals["regressions"] == 1 and totals["token_delta"] == 10


@pytest.mark.parametrize("platform", ["mac", "linux"])
def test_dashboard_settings_survive_service_install(history, tmp_path, monkeypatch, platform):
    from agam.web import service
    home = tmp_path / "fixture"
    root, project, _ = history
    for key, value in (("ROOT", root), ("CWD", project), ("AGENT", "codex")):
        monkeypatch.setenv("AGAM_HISTORY_" + key, str(value))
    path = service.install(home, platform)
    assert all("AGAM_HISTORY_" + key in path.read_text() for key in ("ROOT", "CWD", "AGENT"))
    monkeypatch.setenv("AGAM_HISTORY_CWD", "relative")
    assert "AGAM_HISTORY_" not in service.install(home, platform).read_text()


def test_evaluation_pairs_are_separate_and_immutable(history, monkeypatch):
    args = dict(scenario="handoff", origin="fixture", stale_claims=0, clarifications=1)
    assert record(history, "old", "memory", "passed") == "recorded"
    assert record(history, "job", "baseline", "failed", **args) == "recorded"
    assert record(history, "job", "baseline", "failed", **dict(args, stale_claims=1)) == "conflict"
    assert record(history, "job", "memory", "passed", **dict(args, origin="model")) == "conflict"
    assert record(history, "job", "memory", "passed", **dict(args, clarifications=0)) == "recorded"
    assert record(history, "invalid", "memory", "passed", **dict(args, stale_claims=-1)) == "invalid"
    assert record(history, "old", "baseline", "passed") == "recorded"
    report = dashboard(history)
    assert report["pairs"] == 1 and report["wins"] == 0
    item, = report["evaluations"]
    assert item["wins"] == item["pairs"] == 1 and item["origin"] == "fixture"
    assert item["baseline_clarifications"] == 1 and item["memory_clarifications"] == 0
    assert item["token_delta"] is None
    assert not dashboard(history, agent="claude").get("evaluations")
    for key, val in dict(ROOT=str(history[0]), CWD=str(history[1]), AGENT="codex").items():
        monkeypatch.setenv("AGAM_HISTORY_" + key, val)
    assert data.home({})["effectiveness"]["evaluations"] == [item]


def test_incomplete_evaluations_and_missing_counts_stay_unknown(history):
    args = dict(origin="model", scenario="preference")
    assert record(history, "one", "memory", "failed", **args) == "recorded"
    trial, = dashboard(history)["evaluations"]
    assert trial["pairs"] == 0 and trial["memory_rate"] is None
    assert record(history, "one", "baseline", "passed", stale_claims=0, **args) == "recorded"
    assert record(history, "two", "memory", "passed", stale_claims=0, **args) == "recorded"
    assert record(history, "two", "baseline", "failed", stale_claims=2, **args) == "recorded"
    trial, = dashboard(history)["evaluations"]
    assert trial["memory_stale_claims"] is None and trial["baseline_stale_claims"] == 2
    assert trial["wins"] == trial["regressions"] == 1
    assert trial["memory_rate"] == trial["baseline_rate"] == 0.5
    assert record(history, "bad", "memory", "failed", wide_injections=1, **args) == "invalid"
    root, _, policy = history
    policy["agents"]["codex"]["recall"] = False
    (root / "config.json").write_text(json.dumps(policy))
    assert dashboard(history) == {"status": "denied"}
    assert record(history, "another", "memory", "passed", **args) == "denied"
