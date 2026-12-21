# Agent memory landscape (non-embedding), 2026-12-21

Scope: structure, lifecycle and control mechanisms of agent memory. Vector
retrieval is out of scope. Every link below was opened during the research;
claims that could not be confirmed were dropped. The ranked work list lives in
[`tasks.md`](../../tasks.md).

## 1. Mechanisms in the field

| Mechanism | System | Source |
|---|---|---|
| Labelled, size-capped memory blocks pinned in the prompt | Letta | https://docs.letta.com/guides/agents/memory-blocks |
| Agent edits its own memory through function calls; "memory pressure" warning | MemGPT | https://arxiv.org/html/2310.08560 |
| Background agent that reorganises memory between turns ("sleep-time", now "Dreaming") | Letta | https://docs.letta.com/guides/agents/architectures/sleeptime |
| Bi-temporal edges: valid time (t_valid/t_invalid) and system time (created/expired) | Zep / Graphiti | https://arxiv.org/html/2501.13956v1 |
| Edge invalidation: contradiction closes the old fact, keeps it as history | Zep / Graphiti | https://github.com/getzep/graphiti |
| Episodes: raw inputs kept losslessly; every derived fact traces to its episode | Graphiti | https://github.com/getzep/graphiti |
| ADD / UPDATE / DELETE / NOOP decision per extracted fact | Mem0 | https://arxiv.org/html/2504.19413 |
| remember / recall / improve / forget operations | Cognee | https://docs.cognee.ai/core-concepts/overview |
| Procedural memory as rewritten system-prompt rules | LangMem | https://langchain-ai.github.io/langmem/concepts/conceptual_guide/ |
| Zettelkasten links; new notes rewrite neighbours | A-MEM | https://arxiv.org/html/2502.12110 |
| Recency decay + LLM importance score; threshold-triggered reflection with cited evidence | Generative Agents | https://arxiv.org/html/2304.03442 |
| Working / episodic / semantic / procedural taxonomy | CoALA | https://arxiv.org/html/2309.02427 |
| Itemised playbook, helpful/harmful counters, non-LLM delta merges | ACE | https://arxiv.org/html/2510.04618 |
| Verbal reflection kept for the next trial | Reflexion | https://arxiv.org/abs/2303.11366 |
| Skill library: add only after self-verification | Voyager | https://arxiv.org/html/2305.16291 |
| File memory tool (view/create/str_replace/...); expire unused files | Anthropic | https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool |
| CLAUDE.md hierarchy, path-scoped rules, auto-memory index | Claude Code | https://code.claude.com/docs/en/memory |
| Background-generated memories, skip short sessions, redact secrets | Codex | https://learn.chatgpt.com/docs/customization/memories?surface=app |
| Entities + relations + atomic observations, JSONL | MCP memory server | https://github.com/modelcontextprotocol/servers/tree/main/src/memory |
| Benchmarks for knowledge updates, temporal reasoning, abstention | LongMemEval, LoCoMo | https://arxiv.org/abs/2410.10813, https://arxiv.org/abs/2402.17753 |

## 2. Multi-agent coordination prior art

| System | Mechanism | Source |
|---|---|---|
| Beads | Git-synced issue graph; `bd ready` = unblocked work; atomic `--claim` | https://github.com/steveyegge/beads |
| mcp_agent_mail | Agent inboxes + advisory file reservations with TTL; pre-commit guard | https://github.com/Dicklesworthstone/mcp_agent_mail |
| Claude Code agent teams | Shared task list + mailboxes inside one team | https://code.claude.com/docs/en/agent-teams |
| Claude Code cross-session messaging | Per-session socket; `ListAgents` / `SendMessage` | https://code.claude.com/docs/en/cross-session-messaging |
| agent-coord | SQLite+FTS5: presence, leases, messages, tasks; requires explicit `announce_intent` | https://github.com/The-skomoroh/agent-coord |
| agent-work-mem | Append-only work.log with WORK_START / HANDOFF / WORK_END; "a convention, not enforcement" | https://github.com/daystar7777/agent-work-mem |
| shared-agent-memory | Advisory claims expire after 2 h; handoff "reliable but not guaranteed" | https://github.com/dan-calin/shared-agent-memory |
| Blackboard systems | Specialists post partial results to a shared board | https://en.wikipedia.org/wiki/Blackboard_system |
| Stigmergy | Coordination through traces left in a shared environment | https://en.wikipedia.org/wiki/Stigmergy |
| Leases | Time-limited rights; expiry frees crashed holders | https://en.wikipedia.org/wiki/Lease_(computer_science) |

Pattern: every tool that depends on agents *choosing* to announce, claim or
hand off admits that agents forget. Agam already observes every prompt, tool
call and session end through hooks, so it can coordinate from traces agents
leave anyway (stigmergy) instead of asking them to cooperate.

## 3. What practitioners complain about

Sources: HN threads https://hn.algolia.com/api/v1/items/50779419,
https://hn.algolia.com/api/v1/items/50411467,
https://hn.algolia.com/api/v1/items/50402212; Claude Code issues
https://github.com/anthropics/claude-code/issues/82056 and
https://github.com/anthropics/claude-code/issues/25739; mem0 issue
https://github.com/mem0ai/mem0/issues/5352; Chroma context rot
https://www.trychroma.com/research/context-rot; Breunig
https://www.dbreunig.com/2025/06/22/how-contexts-fail-and-how-to-fix-them.html;
Cognition https://cognition.com/blog/dont-build-multi-agents. Reddit was
unreachable.

1. Memories never expire: "These things just love to add and add but never remove."
2. One-off remarks and brainstorms harden into permanent "facts" with no origin.
3. Contradictory rules pile up; "recency isn't correctness".
4. Wrong scope: memory mixes repos, or is keyed by absolute path instead of git remote.
5. Silent failure: a session cannot tell what loaded or what was truncated.
6. Injected memory is mostly unused (one user measured 5.7% opened).
7. Hidden, unreviewable memory edited without the user knowing.
8. Concurrent sessions overwrite each other; one agent's stop-gap contaminates others.
9. Self-poisoning: one hallucination gets saved and later cited as ground truth.

Better ideas from practitioners:
- Keep raw logs as ground truth; distilled items point back to evidence
  (https://hatchery.build/blog/the-bitter-lesson-for-agent-memory).
- Close, don't delete; retract a bad source and everything derived from it
  (https://github.com/govinargo-labs/cheesedb, mem0 #5352).
- Receipts: record what loaded, what was injected, and whether it was used (#82056).
- Put scope and time on every memory; tie it to git remote and SHA (#25739, HN 50779419).

## 4. Reframe: the expert words for this problem

The owner's intent ("agents work collaboratively without being spoon fed by
the user") could name three problems:

- **Coordination from traces.** Sign: two sessions are live at once and one
  does not know what the other is doing. Term: *stigmergy*.
- **Memory trust.** Sign: an agent acts on a wrong or outdated fact that
  another agent saved. Term: *context poisoning*.
- **Session continuity.** Sign: a new session does not know what the last one
  did. Term: *handoff*.

Continuity already shipped (PR #12) and the word "collaboratively" points to
concurrent work, so the main problem is coordination from traces. Memory trust
is the constraint on every solution, because traces move one agent's text
into another agent's prompt.

Terms, ranked by how much each changes what gets built:

1. **Stigmergy:** agents coordinate through marks left in a shared
   environment, not messages. Names "without being spoon fed". Source:
   https://en.wikipedia.org/wiki/Stigmergy. Ask for: "derive coordination from
   hook traces; add no tool the agent must remember to call."
2. **Blackboard system:** specialists read and write partial results on one
   shared board. Names the shared graph. Source:
   https://en.wikipedia.org/wiki/Blackboard_system. Ask for: "typed board
   entries and a rule for when an agent should act on them."
3. **Lease:** a time-limited right that frees itself on expiry. Names "who is
   working on what right now". Source:
   https://en.wikipedia.org/wiki/Lease_(computer_science). Ask for: "every
   presence entry expires unless refreshed."
4. **Context poisoning:** one bad item in context steers everything after it.
   Names the cross-agent risk. Source:
   https://www.dbreunig.com/2025/06/22/how-contexts-fail-and-how-to-fix-them.html.
   Ask for: "quote, attribute and cap every injected trace."
5. **Bi-temporal validity / edge invalidation:** a fact keeps when it was true
   and when it was retired; contradiction closes the old fact. Source:
   https://arxiv.org/html/2501.13956v1. Ask for: "close, don't delete."
6. **Episodes (provenance):** raw inputs are kept, and each derived fact points
   to its episode. Source: https://github.com/getzep/graphiti. Ask for: "link
   each lesson to the session event it came from."
7. **Context rot:** more context, even one distractor, lowers accuracy. Source:
   https://www.trychroma.com/research/context-rot. Ask for: "inject only what
   changed since the reader last saw it."
8. **Advisory reservation:** a claim that is reported, not enforced. Source:
   https://github.com/Dicklesworthstone/mcp_agent_mail. Ask for: "warn on
   overlap, never block."
9. **Ready work:** tasks with no open blockers, offered to whoever is free.
   Source: https://github.com/steveyegge/beads. Ask for: "derive a ready queue
   from open bugs and decisions."
10. **Procedural memory:** how-to knowledge, separate from facts. Source:
    https://arxiv.org/html/2309.02427. Ask for: "promote repeated verified
    fixes into lesson triggers."
11. **Sleep-time compute:** think about stored context offline, before it is
    needed. Source: https://arxiv.org/abs/2504.13171. Ask for:
    "consolidate the graph in the watchdog, not on the prompt path."

Neighbouring fields that solved the same shape:

- **Ant colonies and swarm robotics (stigmergy).** Carries over: passive
  marks, and evaporation so old marks fade. Breaks: an LLM pays attention cost
  for every mark it reads, so marks must be few and deduplicated. Terms back:
  evaporation = TTL, trace, reinforcement.
- **Distributed systems (leases, presence).** Carries over: heartbeats and
  expiry instead of explicit release. Breaks: an agent cannot be fenced off,
  so a lease is only advice. Terms back: lease, heartbeat, advisory lock.
- **Bitemporal databases and version control.** Carries over: valid time
  versus record time, and notes attached to commits
  (https://git-scm.com/docs/git-notes). Breaks: distilled lessons are prose,
  not atomic rows, so "contradiction" needs judgement. Terms back: valid time,
  supersession, provenance.

What the description did not mention but should care about:

- Trust: any shared memory is an injection path between agents.
- Measurement: no receipts today show what was injected or whether it was used.
- Reach: Cursor cannot take hook injection reliably, so "all agents" needs a
  per-agent fallback.

Rewritten description:

> Agam is a stigmergic blackboard for coding agents. Claude Code, Codex and
> Cursor leave traces through hooks (prompts, edits, session ends) that Agam
> records without the agent calling a tool. Other agents read those traces as
> quoted, attributed, lease-bound evidence, scoped by vault policy and
> injected only when they change. Durable knowledge is distilled off the hot
> path, keeps its provenance and validity time, and is closed rather than
> deleted when it stops being true.
