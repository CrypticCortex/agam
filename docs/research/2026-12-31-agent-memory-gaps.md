# What Agam should build next

**Fix missed and outdated recall before expanding what Agam stores.** In a two-vault experiment, Agam selected eight facts, included four descriptions and silently skipped all four omitted descriptions when asked to use them again in the same session. A different prompt phrasing brought them back. No search backend change is needed to fix this.

31 December 2026 · [Agam at `bebef4e`](https://github.com/CrypticCortex/agam/tree/bebef4e1434f3d09275a7674e092240e777e6069) · Historical baseline and proposals

> This report describes the earlier revision linked above. See the [coordination guide](../memory-coordination.md)
> for the shipped commands and [paired replay results](../memory-coordination.md#offline-release-checks).
> Source line numbers below refer to that earlier revision.

[Local experiments](#what-happened-in-agam) · [30 comparisons](#what-other-systems-do) · [Build sequence](#build-sequence) · [Release checks](#how-to-decide-whether-memory-helped) · [Reproduction](#reproduce-the-local-results)

| Priority | User-visible result | Why this order |
|---|---|---|
| 1 | A relevant instruction can recover a skipped fact or corrected wording. | Reproduced with the current hooks. Smallest change with a clear pass condition. |
| 2 | “Resume PR-42” brings back PR-42 and explains omissions. An unrelated PR cannot supply its launch date. | Directly tests the project's goal of reducing repeated explanations. |
| 3 | Two agents can make independent decisions on the same PR without hiding each other's work. A fixed problem can stop warning. | Current work notes intentionally keep one decision per item and have no explicit resolution. |
| 4 | A reader can tell when a decision's supporting code changed. The operator can see where withdrawn knowledge may still appear. | Shared history can span unequal checkouts. A verified publication can still be out of date. |
| 5 | Maintainers can see when memory helped, misled or made no observable difference. | Start collecting test baselines with step 1. Only change ranking after measuring outcomes. |

## The design test

The [roadmap](../../tasks.md), [coordination plan](../plans/2026-12-29-memory-tier2-tier3.md), [vault design](../plans/2026-07-19-user-defined-vaults-design.md) and [Codex boundary](../architecture/codex-integration.md) set the criteria. This updates the [December 21 survey](2026-12-21-agent-memory-landscape.md). Its suggestions on leases, aliases, receipts and retraction need to be read alongside the newer code.

1. **Reduce user mediation.** Prefer evidence already produced by at least two clients. Count client coverage at the point of delivery. A file written for Cursor does not prove that Cursor read it.
2. **Keep history opt-in.** Quote, redact and attribute evidence. Apply writer and reader policy, the file's owning source and current grants. A derived hint, its name, count or explanation can disclose information too.
3. **Keep ordinary hooks cheap and advisory.** Extend existing scripts. No new dependency, network or model call on the prompt path. Missing coordination data must not block work. Invalid authorization must produce no restricted evidence. Preserve the separate blocking Codex access guard.
4. **Preserve evidence and operator control.** Supersede, withdraw or resolve with a reason. Keep published stores immutable, the web UI read-only and the default history-off experience intact. Background enrichment already has a separate model boundary.
5. **Keep the scope local.** No new messaging, exclusive leases or network protocol. The earlier research deliberately studied non-embedding approaches. Treat that as a design preference and an engineering baseline. The roadmap does not declare a permanent ban on every offline experiment.

### What is already there

| Area | Verified starting point | Boundary that matters |
|---|---|---|
| Graph | [Three-stage matching, related facts and conflict rendering](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L705), [source restoration](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/graph_sources.py#L231), [read-only consolidation](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/graph_consolidation.py#L38). | Different agents' competing wordings appear in private recall. Published vaults omit those alternatives. Same-name changes can be suppressed inside a session. |
| History | [Authorized views](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/history_view.py#L16), targeted search, exact current event lookup, handoffs, decisions, failures, aliases, fork filtering and possible answers. | A current event ID is already a way to fetch omitted text. An old decision ID does not grant access to superseded history. |
| Coordination | [File ownership and overlap](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/activity.py#L110), per-checkout traces with a two-hour lifetime, [command advice](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/failures.py#L34), shared history for linked worktrees and opted-in clones. | Unobserved shell edits stay unobserved. A command match alone does not establish that an old failure still applies. |
| Delivery | [Claude and Cursor use the shared graph. Standard Codex reads selected publications](../../README.md#agam). Separate optional history hooks serve all three with differing event support. | A vault selection is not a universal access boundary. Standard Codex does not write the shared graph. A client can run a worker under a different contract. |
| Measurement | [History receipts](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/recall_receipts.py#L53) and [graph receipts](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/graph_receipts.py#L42) already exist. | Emitting an item, a client consuming it, a reply mentioning it and a task succeeding are four different observations. |

## What happened in Agam

I ran **148 existing tests across seven files** in an isolated home, plus the diagnostic cases below. These used synthetic SQLite data and local subprocesses. They measure what the hook emits. They say nothing about how often a real user encounters the problem or how an external model would respond. No live agent, real history, production graph or upstream service was needed for the experiments.

### 1. Facts can be marked seen before their descriptions fit

I varied the ASCII filler length for eight tools, four per approved Codex vault. Each run started from a new synthetic installation. The same prompt named all eight. I counted actual statement lines and checked them against receipt rows. I then requested every omitted tool by name using an instruction, a fresh-session instruction and a same-session question.

| Filler characters per description | Packet bytes | Statements delivered of 8 | Omitted | Recovered by same-session instruction | By fresh instruction | By same-session question |
|---:|---:|---:|---:|---:|---:|---:|
| 40 | 1,167 | 8 | 0 | — | — | — |
| 120 | 1,807 | 8 | 0 | — | — | — |
| 200 | 1,987 | 6 | 2 | 0 | 2 | 2 |
| 240 | 1,924 | 5 | 3 | 0 | 3 | 3 |
| 300 | 1,860 | 4 | 4 | 0 | 4 | 4 |
| 600 | 2,009 | 4 | 4 | 0 | 4 | 4 |

**Thirteen omitted statements across four deliberately crowded runs. All 13 stayed missing for instructions. All 13 were recoverable by a question or a fresh reader.** A name can appear in the match list without its statement. The 400-byte line cap explains why the two longest inputs can deliver the same count.

[Codex marks each store before merging](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L1412). [Claude marks the selected entities](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L1493). [Budgeting](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L559) drops whole lines while [receipts](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L1364) count only surviving statements. [Selection](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L1324) gives questions a fallback when nothing looks fresh. This explains the mismatch, even though [the existing receipt test](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/tests/test_graph_receipts.py#L106) passes.

A separate Claude hook case used the same fact name twice. The stored quota was 90, then 50. After showing 50, I retracted its source. The graph restored 90. In the same reader session, `use staging-quota` did not show 90, while `what is staging-quota?` did. Deduplication needs a way to recognize changed evidence as well as delivered text.

### 2. A fixed recall budget forces a choice between handoffs and corrections

The [live history hook](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/conversation_capture.py#L181) gives history 6,144 bytes. The [standalone builder](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/continuity.py#L69) defaults to 8,192. I used the hook limit. I created a PR-42 handoff, a later possible answer and one intervening prompt and reply. A new session asked to resume PR-42. The two intervening messages had the same length, varied over 17 deliberately selected sizes. I ran both Claude → Codex and Codex → Claude. The baseline output matched the real hook byte for byte before comparing temporary copies of the builder.

Each column below measures **34 cases**. The first counts packets containing the complete handoff and the body of its possible answer when the intervening text was unrelated. The other three count packets retaining a recent correction in separate, otherwise identical workloads. A stub containing just an ID earns no credit.

| Which evidence goes first | Handoff + answer with unrelated text | Correction in latest reply naming PR-42 | Correction in preceding user prompt naming PR-42 | Same user correction without a work key |
|---|---:|---:|---:|---:|
| Current two recent events | 16 | 28 | 14 | 14 |
| Handoff and answers first | 34 | 20 | 6 | 6 |
| One recent event, then handoff and answers | 26 | 28 | 6 | 6 |
| Keep current order if either recent event names PR-42, otherwise put handoff first | 34 | 28 | 14 | 6 |

All packets stayed under the same cap. With two 2,500-character intervening messages the current hook omitted the named handoff entirely. At 2,700 characters one intervening body became a stub and the handoff and answer reappeared. This is a packing effect. The sample deliberately probes boundaries and cannot estimate a population success rate.

**None of these reorderings is ready to ship.** The conditional rule recovered every pair in the unrelated case but lost eight previously delivered user corrections when the user said “this” instead of naming the PR. A safer next experiment preserves recent user evidence, reserves space for a compact handoff identifier and makes omitted evidence easy to recover. When no body fits, distinguish “available by ID” from “shown”. Test the second-most-recent turn as seriously as the newest reply.

### 3. Same source does not mean same work

| Experiment | Result | What it establishes |
|---|---|---|
| Claude decided to use SQLite on PR-42. Codex added a decision to test both operating systems on PR-42. | Two private events, one current decision. Looking up the first ID through current search returned zero rows. | [The slot](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/work_memory.py#L123) is keyed by kind and work within the source. [Publication](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/work_memory.py#L196) replaces the previous current decision regardless of subject. This is documented behavior, with no data deletion. |
| A PR-42 handoff asked for a launch date. A later PR-99 decision supplied Friday. | The PR-99 record was labelled as a possible answer to PR-42. | [Answer search](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/continuity.py#L60) clears the work filter to find free text. Both records were authorized. The problem is relevance within one source. No source boundary was crossed. No question was automatically closed. |
| Search for four terms, only one of which occurs in the test decision. | One hit, on “regression” alone. | [History search](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/history_view.py#L120) joins up to 16 tokens with OR. Useful for discovery, weak evidence for answering a specific question. |

## What other systems do

This is a purposive comparison of **30 systems, libraries and adjacent tools**, selected for overlap with coding work, cross-session recall, provenance, memory updates or measurable retrieval. It samples the field and does not cover every project. Links point to product documentation, maintainer code or design records. I used those sources to verify features. I did not benchmark the other systems. Dated release notes describe that release. Each recommendation below is my interpretation for Agam.

### Coding assistants

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [GitHub Copilot Memory](https://docs.github.com/en/copilot/concepts/prompting-and-context/copilot-memory) | A repository memory cites supporting code. Agents are instructed to check those citations and can vote on validity. | **Adapt.** Connect a claim to the revision it describes. Prefer an explicit drift indicator to invisible votes or automatic deletion. |
| [Claude Code](https://code.claude.com/docs/en/memory) | Project memory and rules that apply to particular paths. | **Extend.** Claude already has lesson triggers. Add a source-owned path on decisions for Claude and Codex pre-edit advice. Do not turn another session's text into instructions. |
| [Codex](https://learn.chatgpt.com/docs/customization/memories?surface=app) | Builds local summaries and evidence from eligible idle sessions in the background. | **Keep separate.** Agam already queues qualifying sessions. Preserve the standard Codex read-only knowledge contract and opt-in history. Avoid silently importing a second memory store. |
| [Cursor 1.2](https://cursor.com/changelog/1-2) | Introduced approval of background-generated memories. | **Adapt.** Use an explicit review for promoting a failure into reusable advice. Existing vault routing review answers a different question about who can see it. |
| [Devin Session Insights](https://docs.devin.ai/product-guides/session-insights) | Separates useful from misleading knowledge and shows how an item affected a session. | **Build.** Capture a specific adverse outcome and reason separately from “ignored”. Surface it for operator review. |

### Cross-agent work and continuity

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [Engram](https://github.com/Gentleman-Programming/engram/blob/main/docs/ARCHITECTURE.md) | A project, scope and topic key identify the observation to revise. | **Build.** Add an optional decision topic within a work item. Keep prior evidence when revising that topic. |
| [Basic Memory v0.24](https://docs.basicmemory.com/whats-new/v0-24) | An expected checksum detects intervening edits. | **Adapt.** A parent event ID can detect outdated handoffs. Preserve the alternative and warn without blocking a code edit. |
| [Entire](https://docs.entire.com/) | Checkpoints connect a session and its evidence to commits. | **Adapt.** Keep a private revision reference. Avoid publishing transcripts through Git or adding mandatory repository hooks. |
| [Claude-Mem](https://docs.claude-mem.ai/hosted-server) | Search a small index, inspect the timeline around one hit, fetch selected bodies. | **Build.** Existing event lookup covers the last step. A bounded same-session window around a current event fills the gap. |
| [Beads](https://github.com/gastownhall/beads) | Derives ready tasks from dependency and blocker information. | **Defer.** Agam can list unresolved questions with evidence. Readiness requires authoritative task dependencies that handoff prose rarely establishes. Leave ownership and claiming outside Agam. |

### Inspectable state and history

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [Cline Memory Bank](https://docs.cline.bot/best-practices/memory-bank) | Separates current focus from durable project documents and progress. | **Reuse.** Derive a current work view from notes. Avoid a second editable copy that can drift. |
| [Serena](https://oraios.github.io/serena/02-usage/045_memories.html) | Human-readable project and global memories with an onboarding convention. | **Adapt.** An operator preview can show which project, guidance and local decision will apply before a session begins. |
| [Letta MemFS](https://docs.letta.com/concepts/memfs) | Git-backed memory edits, version history and separate worktrees for concurrent background activity. | **Adapt.** Show revision differences and conflicts in the existing local store. Avoid another repository containing private context. |
| [Memvid](https://docs.memvid.com/cli/timeline-and-view) | Timeline inspection and retrieval of individual frames. | **Adapt.** Add bounded, policy-checked investigation of the evidence behind a current handoff. Restrict historical inspection of superseded material separately. |
| [MCP reference memory server](https://github.com/modelcontextprotocol/servers/blob/main/src/memory/README.md) | Individual observations are attached to entities alongside relations. | **Extend.** Track the support for individual relationships. The current entity-level source history is more useful than adopting another transport. |

### Time, revisions and evidence

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [Zep / Graphiti](https://help.getzep.com/v4/facts) and [architecture paper](https://arxiv.org/abs/2501.13956) | Facts have validity intervals and record history. | **Adapt.** Separate when an event occurred from when it was imported. Preserve unknown times. A late transcript should not silently become authoritative. |
| [Supermemory](https://supermemory.ai/blog/how-ai-memory-works/) | Distinguishes an update, an extension and a derived claim. | **Adapt.** Separate an independent decision from a revision. Mark inferred links as suggestions until confirmed. |
| [Google Memory Bank](https://docs.cloud.google.com/gemini/platform/scale/memory-bank/revisions) | Revision records can include pre-consolidation extractions and labels identifying sources. | **Adapt.** Record evidence IDs for known derivations and show which downstream copies need review. Avoid copying private evidence into a publication. |
| [Hindsight](https://hindsight.vectorize.io/blog/2026/03/30/version-0-4-21) | Hashes chunks so unchanged material can skip repeated extraction. | **Measure first.** Fork suppression already removes duplicate recall. Profile repeated background processing separately before adding an extraction cache. Include policy and extractor versions in any cache key. |
| [memU ADR 0006](https://github.com/NevaMind-AI/memU/blob/main/docs/adr/0006-from-memory-item-category-to-tracked-workspace-memorization.md) | Describes tracking workspace memory files and entries as first-class records. | **Adapt.** Agam lists Markdown titles on withdrawal. Track the generated revision so an operator can tell whether the file was later edited by hand. |

### Feedback, procedures and isolation

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [Mem0 Platform](https://docs.mem0.ai/platform/features/feedback-mechanism) | Per-memory feedback includes a reason. | **Build.** Allow “outdated” or “misleading” with an optional redacted reason. Preserve a later human judgment separately from an automatic citation. |
| [Cognee](https://docs.cognee.ai/python-api/improve) | Can apply feedback and promote reviewed session guidance into longer-lived memory. | **Adapt.** Produce candidate lessons from resolved failures, with the relevant events and explicit approval. Never auto-promote a nonzero exit. |
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence) | Thread checkpoints and cross-thread stores serve different roles. | **Keep.** The split between private history, reader views and published knowledge is useful. Use recorded inputs for tests and keep tool execution disabled. |
| [LangMem](https://langchain-ai.github.io/langmem/concepts/conceptual_guide/) | Procedural memory can change future instructions. | **Decline automatic rewrites.** A reviewed lesson with preconditions, a trigger and a verification step can achieve a narrower goal without promoting observations to policy. |
| [Amazon Bedrock AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/episodic-memory-strategy.html) | Separates past episodes from reflections derived across episodes. | **Adapt.** Count independent successful corrections and keep the original failure, fix and evidence linked. Two forks of one trace are one observation for corroboration. |

### Retrieval and context budgets

| Reference | Mechanism | Implication for Agam |
|---|---|---|
| [OpenClaw](https://docs.openclaw.ai/concepts/memory-search) | Diversity reranking and optional recency decay distinguish dated material from evergreen notes. | **Experiment.** Compare diversity across work items after exact matches. Do not let age hide a decision or suppress contradictory accounts. |
| [Mastra](https://mastra.ai/docs/memory/observational-memory) | Observer and Reflector compress growing message history into a shorter log. | **Adapt the separation.** Use compact, attributable state before expensive history. Keep model processing outside interactive hooks and retain underlying evidence. |
| [QMD](https://github.com/tobi/qmd) | Combines full-text search, semantic candidates and model reranking locally. | **Defer.** Measure paraphrase misses against FTS, aliases and concept expansion first. Vector retrieval would not fix any reproduced delivery or supersession case. |
| [OpenViking](https://github.com/volcengine/OpenViking) | Abstracts, overviews and full sources support progressive reading and inspectable retrieval. | **Build a small version.** A work key, event pointer, inclusion reason and budget report are enough to start. Generate no new model summary in the hook. |
| [Memori](https://www.memorilabs.ai/docs/memori-cloud/concepts/how-memory-works) | Attributes memories to an entity, process and session. | **Reuse.** Preserve source, producing client, session and work item independently. Add the missing event or revision link where actually known. |

Two implementation reports help define regression tests. [Claude Code issue 82056](https://github.com/anthropics/claude-code/issues/82056) describes uncertainty about partial context loading. [Graphiti issue 1956](https://github.com/getzep/graphiti/issues/1956) describes a current fact being missed after many revisions. These user reports do not establish how often either problem occurs today. Test actual emitted content and long revision chains locally.

## Build sequence

The command names and fields below are proposals. Each step has its own stop condition. The effort ranges are estimates for one contributor familiar with the repo, including focused synthetic tests. They exclude live client validation and review turnaround.

### 1. Record what the hook actually delivered

**First patch, about 1–2 engineering days.** Benefits Claude and Codex. Start with [graph recall](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_recall.py#L1324), [receipt tests](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/tests/test_graph_receipts.py#L106) and the existing [regression suite](../../tests/test_memory_regression.py).

1. Reproduce the omitted-follow-up case and same-name correction in permanent tests before changing the implementation.
2. Carry an internal origin and item identity through selection, deduplication and final rendering. Return the emitted text and the statement identities that survived. Preserve the original Codex store and version even after merging. The header and match list never count as a delivered statement.
3. Use that one result for receipts and seen state. Do not make suppression depend on the receipt database being writable. Preserve question retries, session isolation and the existing no-history setup. Keep unshown alternatives eligible. For a partial conflict, retain the caveat and surface the omitted side on a targeted follow-up.
4. Follow with revision-aware suppression. Compare the authorized visible wording and conflict state before deciding a fact is unchanged. The current filter runs before fetching wording, so merely adding a digest to the state file is insufficient. Use a bounded lookup or a revision marker to recheck prior matches. Old name-only state should cause at most a safe repeat.

**Done when** all 13 omitted follow-ups recover under these fixtures, unchanged delivered facts remain quiet on repeat instructions, and a restored statement reappears. Test equal names in two vaults, partial conflicts, Unicode, locked receipts, changed grants and standalone copied hooks. Keep the existing 2,048-byte graph recall budget. This cap does not describe all of Claude's separate boot context.

### 2. Keep answers attached to the right work

**Two small changes, about 2–4 days combined.** Benefits both prompt readers and CLI users. Work in [continuity](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/continuity.py#L60), [history view](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/history_view.py#L68) and [history CLI](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/history_cli.py#L85).

| Change | Narrow specification | Acceptance check |
|---|---|---|
| Filter possible answers | Exclude explicitly different work keys **before** the three-result limit. Allow known same-source, direct aliases. Keep unkeyed messages eligible as tentative evidence. Distinguish a weak word match from an explicit decision. | PR-99 cannot be labelled an answer for PR-42. Three unrelated hits cannot crowd out the fourth valid hit. Free-text replies and direct aliases still work. No match closes a question. |
| Explain and expand | Add a read-only preview such as `history context --explain` and `history search --event-id ID --around 2`. Return reasons, bytes and omissions only for currently authorized candidates. No preview receipts. Neighbors stay inside one source, writer and session with current withdrawal, fork and policy checks. | A denied or withdrawn ID reveals no body, neighbor, label or count. A preview changes neither receipts nor seen state. A complete fragment can be retrieved by ID without dumping the transcript. |
| Protect corrections | Test a short work reference when a full handoff cannot fit. Prefer an ID, work key and explicit omission marker over silently losing the target. Display a possible answer only alongside its question or a referent. Preserve recent user corrections, including unkeyed ones. | Improve named coverage with zero lost previously shown corrections on the paired cases. Report complete bodies and pointers separately. If that fails, ship the filter and preview alone. |

The [weekly status example](2026-12-21-use-case-work-item-handoff.md) is a useful follow-up. A bounded, read-only list of changed handoffs since a prior event could supply several work keys without rereading every conversation. Tracker truth and writing style stay with the reporting agent.

### 3. Let related work evolve without silent replacement

**About 3–5 days in slices.** Benefits Claude and Codex immediately through history. Other authorized readers can query the resulting view. Reuse [work-note parsing and slots](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/work_memory.py#L71), [the write transaction](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/conversations.py#L448) and [failure advice](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/failures.py#L34).

- **Independent decisions.** Add an optional bounded topic on explicit decisions. `PR-42 / storage` and `PR-42 / testing` coexist. Another storage decision supersedes only storage. Unkeyed notes keep their current semantics. Preserve the redacted event and prior ID in the authorized index, bump its version and provide deterministic rebuild tests.
- **Stale writers.** A voluntary `--based-on EVENT_ID` identifies what the author read. Compare it atomically against the authoritative current slot because the reader view may lag. An outdated parent becomes a reviewable alternative, never an implicit overwrite. Do not disclose the current ID to a writer without read access. Older imports with unknown order should be labelled for review. Preserve retry deduplication and intentional A → B → A.
- **Resolved failures.** An explicit `history resolve --event-id … --reason …` should retire only the named current warning. Require appropriate source access and a trusted explicit action. Link the resolution to its supporting event or check when available. Keep the history available to authorized inspection. A later failure can reopen the warning. Define retraction of a resolution explicitly and test it. A single successful command does not establish a general fix.

**Done when** both decisions survive, independent writers cannot silently clobber a guarded decision, and a resolved migration warning disappears in a new session without removing another failure with a similar prefix. Test delayed imports, duplicate retries, policy changes, forks, alias cycles and view rebuilds.

### 4. Show where a correction still needs to travel

**About 2–3 days for a read-only impact report, then 3–5 for an opt-in code reference pilot.** This concerns shared graph readers, scoped Codex readers and the operator. Keep these two questions separate.

**Is a published copy behind the source?** [Retraction already lists Markdown entries and warns about published stores](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/graph_cli.py#L65). The [materializer](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/knowledge_materializer.py#L382) verifies snapshots, filters cross-vault names and creates immutable stores. Integrity verification cannot establish whether a later correction made it into the active version.

- First extend the operator report with the affected entity, closed or restored wording status, current publication version, matching exported item if provable, and Markdown review status. If old metadata is insufficient, say “unknown”. Use a private, versioned publication manifest for future mappings. A source hash mismatch alone cannot identify a particular stale fact.
- Verify the report after republishing, including a change that restores earlier text without closing the entity. Never auto-publish, mutate a sealed store, expose private session IDs or copy graph-only evidence into history. A previously delivered packet cannot be recalled from a client.
- Later add source support for [observed relationships](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/hooks/graph_update.py#L84) independently of their endpoints. Preserve manual and pre-tracking relationships. If both endpoints survive but one session was the only source for an edge, mark the edge for review. Keep [private wording history](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/graph_sources.py#L97) separate from published projections.

**Does the evidence still match this checkout?** The [existing entity tool](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/agam_context.py#L307) can show Git history and [lint](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/agam_lint.py#L474) checks paths. Start with an opt-in reference for an explicit decision or failed approach. Record the authorized source, relative tracked path, file content fingerprint and optional commit at observation time. Associate only evidence the writer may provide and the reader may inspect.

Check in an explicit command or bounded background job first. Cache by actual checkout and file state, including dirty changes. Ignore a changed HEAD when the relevant file is unchanged. A new worktree may share history and still disagree about the file. Report **unchanged**, **changed**, **missing** or **unknown**, with the check time. A change prompts verification. It cannot prove a claim false. An unchanged file cannot prove a test still passes.

**Done when** branch changes, dirty files, deletion and a moved file are distinguishable from identical content on another commit. Reject source escapes, symlinks outside the allowed root, nested restricted sources and unauthorized paths without revealing them. Avoid arbitrary path reads from transcript text. A future pre-edit hint should use only fresh, authorized, cached checks. Do not place a repository scan or a test invocation on each prompt.

### 5. Learn from outcomes with separate signals

**About 2–4 days for the initial offline report and feedback split.** Start the fixture set with the first patch. Defer ranking changes. [History feedback](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/recall_receipts.py#L81) currently writes explicit ratings and detected citations into the same outcome field. [Graph usage](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/tools/graph_receipts.py#L52) checks exact names for Claude. Codex and Cursor graph use is unmeasured.

Record delivery, citation or mention, explicit rating and independent task result separately. Keep old ambiguous values labelled as legacy. Never infer approval from silence. Record “wrong”, “outdated” and “irrelevant” separately if a person chooses to give feedback. A reply saying “do not use alpha-tool” contains its name. It should never strengthen that memory automatically.

**Done when** an automatic citation cannot overwrite a negative rating, an unknown outcome stays unknown, scoped diagnostics cannot reveal another reader's activity, and feedback is optional. Start with a local CLI report. A read-only dashboard view can follow.

## How to decide whether memory helped

Published results give different answers depending on the task. The studies below are research papers or preprints using their own harnesses. None evaluated this Agam checkout.

| Evidence | Decision for Agam |
|---|---|
| [VibeMemBench](https://arxiv.org/abs/2609.23570) selected 111 coding targets where history helped in a reference setup. Eleven of twelve tested system and solver pairings failed to beat their matched memory-off condition. | Separate the value of the evidence from the retrieval system's ability to deliver it. Add a hand-picked evidence condition. |
| [DreamBench-SWE](https://arxiv.org/abs/2608.20664) reported 82/180 passes with verbatim event memory versus 21/180 without external memory in its successor audit. It did not establish a winning memory architecture. [MemoryArena](https://arxiv.org/abs/2602.16313) examines interdependent multi-session work. | Include tasks that genuinely require earlier evidence, such as a user decision absent from the repository. Keep a verbatim event baseline. |
| [MemDev-Bench](https://arxiv.org/abs/2610.27524) describes cases where related experience caused errors. In [SWE-Shift](https://arxiv.org/abs/2610.32196) all 17 tested systems did worse after relevant changes. [MemTrace](https://arxiv.org/abs/2610.04838) checks stored evidence against repository state. | Fork an identical setup into unchanged and changed checkouts. Count formerly solved tasks broken by memory separately from newly solved tasks. |
| [REM](https://arxiv.org/abs/2610.27377) tests staged recall of implementation details. [Subtask-level memory](https://arxiv.org/abs/2602.21611) studies matching the phase of work. [Stratum](https://arxiv.org/abs/2610.36153) measures file localization in a cross-model handoff on eight bugs. | Test lightweight startup, targeted pre-edit context and deliberate expansion separately. Finding the file and fixing the bug deserve separate scores. |
| [Task-conditioned memory utility](https://arxiv.org/abs/2611.03930) measures paired performance and cost. [DejaVuBench](https://arxiv.org/abs/2612.10884) highlights variation across runs. [LongMemEval](https://arxiv.org/abs/2410.10813) includes updates, temporal reasoning and abstention. | Measure time, tokens, repeated work and false confidence alongside correctness. Repeat live trials with the same budgets. |

### Proposed release checks

1. **Fast checks on every patch.** Keep the [existing ten scenario groups](../../tests/test_memory_regression.py). Add the failing follow-ups, one-name corrections, two topics, unrelated PR dates, delayed imports, retracted evidence, dirty worktrees and within-budget contradictions. Label each fixture with required and forbidden evidence IDs. Count body, pointer and silence separately.
2. **Compare the same cases.** Use unchanged and changed copies of the same checkout. Vary the writer and reader in both directions, use the same time cutoff and byte budget, and hold back some cases while tuning. Report exact counts, context bytes and p50/p95 hook time. Check cold and warm runs. Treat any new unauthorized content, obsolete direct advice or lost known user correction as a release blocker for the proposed change.
3. **Measure task outcomes separately.** For an opt-in live pilot, begin with 12 paired tasks, two client directions, three conditions and three repetitions. That is 216 runs before adding checkout variants. Compare memory off, current Agam and hand-picked authorized evidence, then add the candidate if the evidence actually helps. Pin the client, model, commit and tool budget. Use isolated memory per run. Score executable tests, compliance with a recorded user decision, unnecessary commands, time and tokens. Report wins and regressions per task. This pilot would still need a power analysis before drawing wider conclusions.
4. **Keep learning reversible.** Do not let counts affect ranking until there is a held-out gain. Require no forbidden evidence, no lost corrections in the fixed tests and no regression in task completion within the agreed budget. If the hand-picked condition fails, revisit the task or evidence. If only Agam fails, inspect selection, packing and delivery before changing storage.

### What to do with the existing roadmap

| Open item | Decision |
|---|---|
| Automatic failure extraction | **Keep gated.** Start by collecting labelled examples including expected nonzero results, wrong working directory, flaky tests, resolved problems and genuine repeatable failures. Measure false warnings before proposing advice. |
| Cursor delivery | **Verify separately.** Test a unique harmless marker at session start, after a rule changes mid-session, after expiry and after access changes. A successful file write proves only that the file exists. |
| Recall quality | **Move the test work earlier.** Use real opt-in receipts for delivery patterns and synthetic cases for controlled comparisons. A high citation count alone cannot establish usefulness. |
| Codex failures | **Narrow the blocker.** The [current Codex hook reference](https://learn.chatgpt.com/docs/hooks) says Bash `PostToolUse` fires even for nonzero exits. It describes a tool-specific `tool_response` without promising a stable structured Bash status field in that table. [Agam wires failure capture for Claude](https://github.com/CrypticCortex/agam/blob/bebef4e1434f3d09275a7674e092240e777e6069/src/agam/continuity_install.py#L156). Verify the contract with versioned success, nonzero and interrupted payloads. Avoid inferring status from free-form output or the hook's own exit code. |

### What to postpone or exclude

- **Cross-client vault enforcement needs its own design.** First expose an accurate per-client preview of shared versus scoped access. Giving Claude and Cursor the same selected recall projection is useful only if boot, lessons, generated rules and direct file permissions are accounted for. A recall filter alone cannot constrain a client with unrestricted filesystem access. [The vault design](../plans/2026-07-19-user-defined-vaults-design.md) spells out the current distinction. [Research on derivation-aware access](https://arxiv.org/abs/2610.07258) also stresses that enforcement depends on complete provenance.
- **Postpone a vector database, graph replacement, autonomous rewriting and universal time-travel queries.** First establish a measured failure that the simpler approach cannot fix. Preserve historical evidence without allowing an old query to bypass current access or withdrawal.
- **Keep messaging, remote sync, mandatory agent calls, automatic execution, exclusive file reservations and silent deletion out of this work.** They change the operating model or conflict with the [coordination constraints](../../tasks.md#constraints).

## Reproduce the local results

The result above used the project's existing virtual environment. The seven focused suites passed in 20.78 seconds. The 145 diagnostic cases took 37.85 seconds on this run. Durations vary. These diagnostics intentionally print observed behavior, including defects. A green diagnostic run means the harness ran and its internal checks held. It does not assert that the product behaved ideally.

The 145 cases comprise six graph size cases, one restoration, one decision pair, one cross-item check and 136 two-client history cases. The latter contain 17 sizes × two client directions × four correction placements. Each history case compares the shipped policy to three temporary variants. Only the baseline uses the real hook process. The alternatives call the same builder from disposable copies of the module. The script checks baseline equality and the byte limit on every case. No application files are edited.

Copy this report to the same relative path in a disposable checkout of `bebef4e`. From that checkout, the following commands run the original suites and extract the diagnostic appendix into a temporary directory. Review the appendix first. The runner expects a checkout with development dependencies already installed. The `rtk` prefix is the command wrapper used for this run and can be omitted on machines without it.

```sh
rtk proxy .venv/bin/python - <<'PY'
import os
from pathlib import Path
import subprocess
import sys
import tempfile

report = Path("docs/research/2026-12-31-agent-memory-gaps.md").read_text()
probe = report.split("\n```python\n", 1)[1].split("\n```\n", 1)[0]
suites = ["memory_regression", "graph_receipts", "scoped_knowledge_e2e",
          "continuity", "work_memory", "work_aliases", "graph_recall"]
with tempfile.TemporaryDirectory() as path:
    root = Path(path)
    (root / "home").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGAM_")}
    env.update(HOME=str(root / "home"), PYTHONPATH=".:src")
    run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short"]
    subprocess.run(run + [f"tests/test_{s}.py" for s in suites], env=env, check=True)
    script = root / "test_agam_probes.py"
    script.write_text(probe)
    result = subprocess.run(run + ["-s", str(script)], env=env, check=True,
                            text=True, stdout=subprocess.PIPE)
    print(result.stdout)
    for case in ("none", "reply", "prompt", "implicit"):
        rows = [list(map(int, fields[4:])) for line in result.stdout.splitlines()
                if (fields := line.lstrip(".").split()) and fields[0] == "history"
                and fields[3] == case]
        assert len(rows) == 34
        for name, i in zip(("current", "first", "one", "conditional"), (0, 5, 10, 15)):
            print(case, name, "pairs", sum(r[i] and r[i+1] for r in rows),
                  "corrections", sum(r[i+4] for r in rows))
PY
```

<details>
<summary>Diagnostic appendix · synthetic data and temporary policy variants</summary>

`codex` rows give filler size, packet bytes, shown, omitted and three recovery counts in the order of the table. `correction` shows whether the expected wording appeared before withdrawal, on retry and on a question. `decisions` prints stored, current, old-ID and partial-query counts. Each `history` row identifies the reader, filler length and correction case. It then gives four groups of five values in the order of the comparison table. Each group holds handoff body, answer body, intervening bodies, bytes and correction body. `other work` shows work keys and whether each was linked as a possible answer.

```python
"""Run as an isolated pytest module from the Agam root. Diagnostic output only."""
import json
import sqlite3
import importlib.util
from pathlib import Path
import pytest
from tests.conftest import _isolate_agam_env, guard_claude_files, history
from tests.test_graph_receipts import _add, _rows, _run_hook, scoped_graph_env
from tests.test_memory_regression import memory, HOOKS


@pytest.mark.parametrize("length", [40, 120, 200, 240, 300, 600])
def test_budget(kg_env, tmp_path, length):
    env, _, _ = kg_env
    scopes = Path(env["AGAM_KNOWLEDGE_SCOPE_ROOT"])
    names = []
    for role, prefix in [("GUIDANCE", "a"), ("SOLUTIONS", "b")]:
        scope = env[f"AGAM_TEST_{role}_ID"]
        (store,) = (scopes / scope).glob("*/graph.db")
        for word in ("one", "two", "three", "four"):
            names.append(f"{prefix}-wide-{word}")
            _add(store, (names[-1], f"[VAULT:{scope}] " + "x" * length))

    def send(prompt, session="s1"):
        r = _run_hook(env, {"session_id":session, "prompt":prompt}, cwd=str(tmp_path))
        assert r.returncode == 0 and not r.stderr
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    packet = send("compare " + " ".join(names))
    shown = {line.split()[0] for line in packet.splitlines() if " [tool]: " in line}
    assert shown == {r[2] for r in _rows(scopes.parent)}
    missing = [n for n in names if n not in shown]
    def recall_count(pattern, fresh=False):
        return sum(n+" [tool]" in send(pattern.format(n), n if fresh else "s1") for n in missing)
    print("codex", length, len(packet.encode()), len(shown), len(missing),
          recall_count("use {}"), recall_count("use {}", True), recall_count("what is {}?"))


def test_correction(memory):
    memory.learn("first", {"Staging Quota": "Staging quota is 90."})
    memory.learn("second", {"Staging Quota": "Staging quota is 50."})
    def send(prompt):
        return memory.run(HOOKS/"graph_recall.py", payload={"session_id":"reader", "prompt":prompt})
    initial = send("use staging-quota")
    memory.agam("kg", "retract", "--agent", "claude", "--session", "second")
    retry = send("use staging-quota")
    question = send("what is staging-quota?")
    print("correction", "quota is 50" in initial, "quota is 90" in retry, "quota is 90" in question)


def test_decisions(memory):
    a = memory.note("decision", "Use SQLite for persistence", "--work", "PR-42", session="a")
    memory.note("decision", "Run regression tests on both operating systems", "--work", "PR-42",
                session="b", agent="codex")
    def count(*args):
        return len(json.loads(memory.agam("history", "search", *args, "--agent", "codex",
                                          "--root", memory.root, "--cwd", memory.project)))
    with sqlite3.connect(memory.root/"private/evidence.sqlite") as db:
        print("decisions", db.execute("select count(*) from events").fetchone()[0],
              count("--work","PR-42"), count("--event-id",a["event_id"]),
              count("Postgres replication regression eeprom"))


@pytest.mark.parametrize("length", [100, 2000, 2200, 2300, 2400, 2500, 2600, 2700, 3000, 4500, 4800, 5000, 5200, 5400, 5600, 5800, 6000])
@pytest.mark.parametrize("writer,reader", [("claude","codex"), ("codex","claude")])
@pytest.mark.parametrize("correction", ["none", "reply", "prompt", "implicit"])
def test_history(memory, length, writer, reader, tmp_path, correction):
    from agam import continuity
    original = Path(continuity.__file__).read_text()
    order = "*recent[:2], *handoffs[:1], *answers,"
    assert original.count(order) == 1
    def variant(name, new_order):
        draft = tmp_path / (name + ".py")
        modified = original.replace(order, new_order)
        if name == "conditional":
            anchor = "            answers = _possible_answers"
            assert modified.count(anchor) == 1
            modified = modified.replace(anchor,
                "            keep = not named or any(view.named_work(r['text'], project=project) == named"
                " for r in recent[:2])\n" + anchor)
        draft.write_text(modified)
        spec = importlib.util.spec_from_file_location("agam." + name, draft)
        alt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(alt)
        return alt.context_for(memory.root, **options)

    h = memory.note("handoff", "--work", "PR-42", "--state", "parser built", "--next", "ship it",
                    "--open", "Which launch date?", session="author", agent=writer)["event_id"]
    memory.hook(writer, "UserPromptSubmit", "later", prompt="The launch date is Friday")
    warning = "Correction PR-42 stays blocked. "
    if correction == "implicit":
        warning = "Correction this stays blocked. "
    question = (warning if correction in ("prompt", "implicit") else "") + "Tidy the lobby. " * 600
    reply = (warning if correction == "reply" else "") + "The lobby is tidy. " * 600
    memory.turn("other", 1, question[:length], reply[:length], agent=writer)
    packet = memory.hook(reader, "UserPromptSubmit", "reader", prompt="Resume PR-42")
    options = dict(agent=reader, cwd=str(memory.project), session_id="reader",
                   prompt="Resume PR-42", limit_bytes=6144)
    assert packet == continuity.context_for(memory.root, **options)
    first = variant("first", "*handoffs[:1], *answers, *recent[:2],")
    one = variant("one", "*recent[:1], *handoffs[:1], *answers, *recent[1:2],")
    conditional = variant("conditional",
        "*(recent[:2] if keep else []), *handoffs[:1], *answers, *(recent[:2] if not keep else []),")

    def stats(body):
        assert len(body.encode()) <= 6144
        rows = [json.loads(line) for line in body.splitlines()[1:]]
        return (int(any(r["event_id"] == h and "text" in r for r in rows)),
                int(any(r.get("possible_answer_to") == h and "text" in r for r in rows)),
                sum(r["session_id"] == "other" and "text" in r for r in rows),
                len(body.encode()), int("stays blocked" in body))
    print("history", reader, length, correction, *stats(packet), *stats(first), *stats(one), *stats(conditional))


def test_cross_item(memory):
    h = memory.note("handoff", "--work", "PR-42", "--state", "parser built", "--next", "ship it",
                    "--open", "Which launch date?", session="author")["event_id"]
    memory.note("decision", "The launch date is Friday", "--work", "PR-99", session="unrelated")
    print("other work", [(r.get("work"), r.get("possible_answer_to") == h) for r in memory.ask("Resume PR-42")])
```

</details>
