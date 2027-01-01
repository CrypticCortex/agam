# Does shared memory help finish a task?

**The fixture run verified three mechanisms. Model impact is still unknown.**
No compatible local generative model was available. No hosted inference was
used. [Run the experiments](../memory-coordination.md#reproduce-the-synthetic-paired-evaluations)
to produce fresh observations.

## Comparison from the scripted run

[Five matched pairs per scenario](paired-memory-fixture.csv), January 1, 2027. Each cell goes from memory
disabled to memory enabled. Completion requires both probes to pass.

| Task | Completed | Stale claims | Clarification requests | Total elapsed ms |
| --- | --- | --- | --- | --- |
| Handoff | 0/5 → 5/5 | 0 → 0 | 10 → 0 | 0 → 59 |
| Preference correction | 0/5 → 5/5 | 0 → 0 | 0 → 0 | 0 → 11 |
| Budget-limited recall | 0/5 → 5/5 | 0 → 0 | 5 → 0 | 0 → 26 |

In the CSV, a blank means unmeasured. Primary and control columns identify
the two checks by role. In `comparison.json`, the flags follow execution order,
so the unrelated control comes first in the budget case.

The scripted reader asks when evidence is missing or uses the stated default.
That design explains the baseline failures. The repeated passes check
reproducibility. They give no estimate of model variance, user time saved or
the probability of success in a real repository. No tokenizer ran, so token
counts are missing. Sub-millisecond runs round down to zero. Time varies by
machine. There were **zero live model pairs** in all three scenarios.

## What changed for the receiver

1. **Handoff.** A synthetic Claude writer edits a tracked file in a real linked
   Git worktree and leaves a PR-42 note for a Codex reader. Both arms get the
   same worktree and branch choices. The receiver must identify the checkout,
   branch, edited state, tracked path, file match, reported test status and next
   step. The second probe changes the anchored file. A previous pass must become
   unknown and the next action must be to recheck. Agam compares file contents.
   It does not rerun the test or independently verify the author's branch label.
   This distinction helps a receiver avoid treating a historical pass as current.
2. **Correction.** The writer sets a project separator to comma, verifies its
   visibility and explicitly replaces it with pipe. The reader must produce
   `red|blue` in the project and `red/blue` in a second authorized project.
   The old comma choice must be absent. The baseline can silently pick a wrong
   default without asking anything. A lower question count alone misses this.
3. **Budget.** An older decision sets the quartzlistener port to 7319. Eight
   later turns compete for space. The first prompt selects the decision but
   omits its body at 700 bytes. The same prompt fits it at 1,400 bytes. The
   receiver must use `localhost:9000` for an unrelated metrics endpoint, then
   `localhost:7319` for the targeted implementation request at 700 bytes.
   Agam limits history by serialized UTF-8 bytes, a proxy for token pressure.
   The separate wider control **injected the unrelated fact in 5/5 replays**
   at 1,400 bytes. Both prompts mention a port. This is a relevance problem
   within an authorized project. A larger context allowance can admit noise.
   The main score covers the 700-byte case only.

## Protocol and interpretation

The runner constructs disposable local histories, then uses Agam's normal
capture, preference, file verification and continuity APIs. The writer and
reader names are policy roles. Neither invokes an agent client. Output goes
to a new synthetic reader database through PR #19's `effectiveness.record`.
The existing dashboard joins matching task keys inside a reader, project and
policy. Replays cannot mix origins or scenarios. Old records remain manual.
The JSON report contains metrics and probe pass flags, with no raw replies,
transcripts or local model paths.

Each pair shares the same prompt, environment, starting files, permissions,
model file and sampling parameters. Each probe starts with a reset model and
no tools. The only treatment is adding the authorized history packet. The
runner checks that each replay returns the original packet. The controls are
independent snapshots, so the fresh answer cannot inform the stale response.
The starting note, preferences and budget pressure are scripted. The reader
chooses the response. This tests bounded decisions, not autonomous coding or
a whole conversation.

For repetition i starting at zero, the two prompts use seeds 4200 + 2i and
4201 + 2i in both arms. Arm order alternates. Local inference uses CPU,
temperature 0.4, a 4,096-token context and a 256-token response cap. The report
records model file digest and runtime version. Different hardware, captured
timestamps and runtime versions can affect results. Compare wins and regressions
across repeated pairs before drawing conclusions. One synthetic project cannot
establish a general effect.

Answers must match all requested JSON fields exactly with an empty questions
array. With memory enabled, the 700-byte budget probe also requires the selected
fact in the targeted packet and excludes it from the unrelated packet. An
obsolete or out-of-scope preference in the packet fails that probe even if the
answer happens to be correct. These failures stay in the denominator. A setup
failure, such as an initial packet that never experienced budget pressure,
stops the experiment instead.

Each nonempty question counts as a request for clarification. No user
answers are simulated. Stale claims count explicit reuse of the obsolete
separator or invalidated handoff fields. A wrong worktree or a cross-project
preference also fails the task. Invalid JSON fails with missing counts.
Unobserved counts stay missing in totals. A model can still guess correctly.

The timer covers retrieval and both responses, excluding fixture construction,
snapshot reset, model loading, grading and the separate wider control. Failed
attempts contribute time and tokens too. Tokens are the local runtime's prompt
plus completion counts across both probes. Time and token deltas use matched
measurements only. The dashboard labels fixtures and model observations
separately and excludes both from manual totals.
