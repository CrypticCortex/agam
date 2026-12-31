"""Offline cross-client replay. Run pytest -s to see packet sizes and builder timings."""

import json
import shutil
from statistics import median, quantiles
from time import perf_counter

import pytest

from agam import continuity, work_memory
from tests.test_conversations import capture


LENGTHS = (100, 2000, 2200, 2300, 2400, 2500, 2600, 2700, 3000, 4500, 4800, 5000, 5200, 5400, 5600, 5800, 6000)
HANDOFF = work_memory.format_note("handoff", "PR-42", {
    "State": "parser built", "Next": "ship it", "Open": "Which launch date?",
})
ANSWER = "The launch date is Friday"


@pytest.mark.parametrize("writer,reader", [("claude", "codex"), ("codex", "claude")])
@pytest.mark.parametrize("correction", ["none", "reply", "prompt", "implicit"])
def test_handoff_replay(history, writer, reader, correction):
    """Run the same 17 histories per direction, varying only where the correction appears."""
    root, project, policy = history
    warning = "Correction this stays blocked. " if correction == "implicit" else "Correction PR-42 stays blocked. "
    question = (warning if correction in ("prompt", "implicit") else "") + "Tidy the lobby. " * 600
    reply = (warning if correction == "reply" else "") + "The lobby is tidy. " * 600
    bodies, pairs, corrections = set(), set(), set()
    sizes, times = [], []
    for length in LENGTHS:
        # Separate stores keep revisions, fork detection and ranking independent of case order.
        case = root / str(length)
        case.mkdir()
        shutil.copy(root / "config.json", case)

        def add(session, turn, role, text, agent=writer, note=False):
            result = capture((case, project, policy), agent=agent, session_id=session,
                             turn_id=turn, role=role, text=text, note=note)
            assert result["status"] == "ready"
            return result["event_id"]

        handoff = add("author", "note", "assistant", HANDOFF, note=True)
        answer = add("later", "t1", "user", ANSWER)
        prompt_id = add("other", "other-1", "user", question[:length])
        reply_id = add("other", "other-1", "assistant", reply[:length])
        hidden = add("reader", "t1", "user", "Resume PR-42", agent=reader)

        start = perf_counter()
        packet = continuity.context_for(case, agent=reader, cwd=str(project), session_id="reader",
                                        prompt="Resume PR-42", limit_bytes=continuity.HOOK_HISTORY_BYTES)
        times.append((perf_counter() - start) * 1000)
        sizes.append(len(packet.encode()))
        assert sizes[-1] <= 6144
        assert hidden not in packet and "Resume PR-42" not in packet
        rows = {row["event_id"]: row for row in map(json.loads, packet.splitlines()[1:])}
        assert handoff in rows, length
        if rows[handoff].get("text") == HANDOFF:
            bodies.add(length)
            if rows.get(answer, {}).get("text") == ANSWER and rows[answer].get("possible_answer_to") == handoff:
                pairs.add(length)
        else:
            assert rows[handoff]["note"].startswith("text omitted")
        expected = reply_id if correction == "reply" else prompt_id
        if rows.get(expected, {}).get("text", "").startswith(warning):
            corrections.add(length)

    print(f"{writer} -> {reader} {correction} n={len(LENGTHS)} bodies={len(bodies)} pairs={len(pairs)} "
          f"corrections={len(corrections)} bytes(median/max)={median(sizes)}/{max(sizes)} "
          f"ms(p50/p95)={median(times):.2f}/{quantiles(times, n=20, method='inclusive')[-1]:.2f}")
    if correction == "none":
        assert len(bodies) >= 15 and len(pairs) >= 11
    else:
        # Keep every correction delivered by the original hook, even if a different one now fits.
        required = LENGTHS[:14] if correction == "reply" else LENGTHS[:7]
        assert set(required) <= corrections
