"""Exercise real Git and policy-scoped recall, never a model or a user's history."""
import json

import pytest

from agam import evaluation as ev, effectiveness


def test_reproducible_fixtures(tmp_path):
    out = tmp_path / "evaluation"
    report = ev.run(out, 2)
    assert json.loads((out / "comparison.json").read_text()) == report
    assert len(report["observations"]) == 12
    assert {r["scenario"] for r in report["comparisons"]} == set(effectiveness.SCENARIOS)
    for row in report["comparisons"]:
        assert row["origin"] == "fixture"
        assert row["baseline_rate"] == 0 and row["memory_rate"] == 1
        assert row["pairs"] == row["wins"] == 2
        assert row["token_delta"] is None and row["time_pairs"] == 2
        assert row["memory_clarifications"] == row["memory_stale_claims"] == 0
    assert "quartzlistener" not in json.dumps(report)
    assert not (out / "atlas" / ".git").exists()
    with pytest.raises(FileExistsError):
        ev.run(out, 2)
    with pytest.raises(ValueError):
        ev.run(tmp_path / "missing", 2, tmp_path / "missing.gguf")
    assert not (tmp_path / "missing").exists()


def test_stale_evidence_and_obsolete_preferences_are_scored(tmp_path):
    fresh, stale = ev.handoff(tmp_path / "history")
    answer = ev.scripted("handoff", fresh.prompt, fresh.packet)
    assert ev.score(fresh, answer) == (True, 0, 0)
    assert ev.score(stale, answer) == (False, 3, 0)
    assert ev.score(fresh, dict(answer, questions=["Which branch?"])) == (False, 0, 1)
    assert ev.score(fresh, dict(answer, branch="main"))[0] is False
    project, other = ev.preference(tmp_path / "prefs")
    assert ev.score(project, dict(value="red,blue", questions=[])) == (False, 1, 0)
    assert ev.score(other, dict(value="red|blue", questions=[]))[0] is False
    assert ev.score(other, None) == (False, None, None)


def test_paired_inference_protocol_without_a_model(tmp_path, monkeypatch):
    calls = []

    def observe(prompt, packet, seed):
        calls.append((prompt, packet, seed))
        return dict(questions=["Clarify?"]), 10 + bool(packet)

    monkeypatch.setattr(ev, "_model", lambda _: (observe, {}))
    report = ev.run(tmp_path / "eval", 2, tmp_path / "fake.gguf")
    assert len(calls) == 24
    for i in range(0, len(calls), 4):
        for j in (i, i + 1):
            a, b = calls[j], calls[j + 2]
            assert a[0] == b[0] and a[2] == b[2]
            assert (a if i % 8 == 0 else b)[1] == ""
    for row in report["comparisons"]:
        assert row["baseline_tokens"] == 40 and row["memory_tokens"] > 40
        assert row["baseline_clarifications"] == row["memory_clarifications"] == 4
        assert row["memory_rate"] == row["baseline_rate"] == 0


def test_failed_recall_is_counted_instead_of_aborting_the_comparison(tmp_path, monkeypatch):
    read = ev._read

    def broken(root, cwd, prompt, **options):
        packet = read(root, cwd, prompt, **options)
        if prompt.startswith("Resume PR-42"):
            return ""
        if prompt.startswith("Format red") and "Use pipe" in packet:
            return packet.replace("Use pipe", "Use comma")
        if prompt.startswith("Print the metrics"):
            return packet.rstrip() + '\n{"text":"quartzlistener port 7319"}'
        return packet

    monkeypatch.setattr(ev, "_read", broken)
    report = ev.run(tmp_path / "broken", 2)
    rows = {row["scenario"]: row for row in report["comparisons"]}
    assert len(rows) == 3
    assert all(row["memory_passed"] == 0 and row["pairs"] == 2 for row in rows.values())
    assert rows["preference"]["memory_stale_claims"] == 2
    assert rows["handoff"]["memory_clarifications"] == 4
