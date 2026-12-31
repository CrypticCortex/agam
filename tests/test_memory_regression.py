"""Memory regression set: what an agent receives after realistic changes to memory.

Every step goes through a shipped entry point in its own process, without a model.
"""

import itertools
import json
import os
import pty
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
HOOKS = SRC / "agam" / "hooks"


class Memory:
    """One user's graph and history, reached only through hooks and commands."""

    def __init__(self, tmp_path, history):
        self.tmp = tmp_path
        self.root, self.project, _ = history
        self.home = tmp_path / "agam"
        self.kg = self.home / "knowledge" / "graph.db"
        self.kg.parent.mkdir(parents=True)
        with sqlite3.connect(self.kg) as db:
            db.executescript((ROOT / "knowledge" / "graph-schema.sql").read_text())
        (self.home / "AGAM.md").write_text("# Agam\n\n## What I've Learned\n\n")
        (self.home / "THISAI.md").write_text("# Thisai\n")
        (self.home / "SUVADU.md").write_text("# Suvadu\n")
        self.sessions = (f"reader-{number}" for number in itertools.count())
        missing = str(tmp_path / "missing")
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "PYTHONPATH": str(SRC),
            "TMPDIR": self._tmpdir(), "AGAM_HOME": str(self.home), "AGAM_KG_PATH": str(self.kg),
            "AGAM_MEMORY_DIR": str(self.home / "memory"), "AGAM_RECALL_AGENT": "claude",
            "AGAM_CONTEXT_TOOL": missing, "AGAM_VAULT_DIR": missing, "AGAM_SESSIONS_DIR": missing,
        }

    def _tmpdir(self):
        """The hooks keep per-session state here; a new one forgets which sessions ran."""
        path = self.tmp / f"tmp-{len(list(self.tmp.glob('tmp-*')))}"
        path.mkdir()
        return str(path)

    def run(self, *argv, payload=None, **env):
        result = subprocess.run(
            [sys.executable, *map(str, argv)], env={**self.env, **env}, cwd=self.project,
            input=json.dumps(payload or {}), capture_output=True, text=True, timeout=60,
        )
        if result.returncode or result.stderr:
            raise RuntimeError(f"{argv}: exit {result.returncode}: {result.stderr}")
        return result.stdout

    def agam(self, *args):
        return self.run("-m", "agam.cli", *args)

    # Graph writers and the prompt hook that reads the graph.

    def refresh(self):
        """What the Stop hook runs after it changes the graph."""
        self.agam("kg", "refresh-cache")
        self.agam("kg", "build-index")

    def learn(self, session, facts, *, agent="claude", obsolete=(), kind="lesson"):
        path = self.tmp / "proposals.json"
        path.write_text(json.dumps({
            kind: [{"title": title, "body": body} for title, body in facts.items()],
            "obsolete": [{"name": name, "reason": "changed"} for name in obsolete],
        }))
        applied = json.loads(self.run(SRC / "agam" / "tools" / "apply_proposals.py", path,
                                      AGAM_SOURCE_AGENT=agent, AGAM_SOURCE_SESSION=session))
        self.refresh()
        return applied

    def stop(self, session, text):
        transcript = self.tmp / f"{session}.jsonl"
        transcript.write_text((json.dumps({"type": "user", "message": text}) + "\n") * 3)
        self.run(HOOKS / "graph_update.py", TMPDIR=self._tmpdir(),
                 payload={"session_id": session, "transcript_path": str(transcript)})

    def recall(self, prompt):
        """The graph context a new session receives with this prompt."""
        out = self.run(HOOKS / "graph_recall.py",
                       payload={"session_id": next(self.sessions), "prompt": prompt})
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""

    # History writers and the lifecycle hook that reads the history.

    def note(self, action, *args, session, agent="claude"):
        return json.loads(self.agam("history", action, *args, *self._scope(agent, session)))

    def _scope(self, agent, session):
        return ["--agent", agent, "--session", session, "--root", str(self.root), "--cwd", str(self.project)]

    def alias(self, old, new):
        """An alias needs a person, so the command gets a real terminal."""
        reader, terminal = pty.openpty()
        try:
            subprocess.run(
                [sys.executable, "-m", "agam.cli", "history", "alias", "--work", old, "--to", new,
                 *self._scope("claude", "user")],
                stdin=terminal, stdout=terminal, env=self.env, cwd=self.project, check=True, timeout=60,
            )
        finally:
            os.close(terminal)
            os.close(reader)

    def hook(self, agent, event, session, **fields):
        turn = {"claude": "prompt_id", "codex": "turn_id"}[agent]
        payload = {"hook_event_name": event, "session_id": session, turn: "t1", "cwd": str(self.project), **fields}
        out = json.loads(self.run(HOOKS / "conversation_capture.py", "--agent", agent,
                                  "--history-root", self.root, payload=payload))
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def turn(self, session, number, prompt, reply, agent="claude"):
        key = {"claude": "prompt_id", "codex": "turn_id"}[agent]
        self.hook(agent, "UserPromptSubmit", session, prompt=prompt, **{key: f"{session}-{number}"})
        self.hook(agent, "Stop", session, last_assistant_message=reply, **{key: f"{session}-{number}"})

    def ask(self, prompt, agent="codex"):
        """The history records a new session receives with this prompt."""
        packet = self.hook(agent, "UserPromptSubmit", next(self.sessions), prompt=prompt)
        return [json.loads(line) for line in packet.splitlines()[1:]]

    def before_command(self, session, command, agent="codex"):
        return self.hook(agent, "PreToolUse", session, tool_name="Bash", tool_input={"command": command})


@pytest.fixture
def memory(tmp_path, history, guard_claude_files):
    return Memory(tmp_path, history)


@pytest.fixture
def stocked(memory):
    """A small graph with a fact of each kind, written by three sessions."""
    memory.learn("seed-1", {
        "Parser Cache Location": "The parser cache lives in redis.",
        "Gateway Timeout Limit": "The gateway gives up after 40 seconds.",
        "Badge Printer Queue": "Badges print from the lobby queue.",
    })
    memory.learn("seed-2", {"Printer Badge Queue": "Lobby badges have their own queue."}, agent="codex")
    memory.agam("kg", "entity", "ledger-storage", "decision", "Keep the ledger in postgres.")
    memory.stop("seed-3", "Work in /workspaces/coding/zephyr and run npm install leftpadder")
    memory.refresh()
    return memory


def _texts(records):
    return [record["text"] for record in records]


def _decisions(records):
    return [record["text"].split("Decision: ")[1] for record in records if record.get("kind") == "decision"]


# 1. Stale fact

def test_superseded_fact_gives_way_to_its_replacement(stocked):
    question = "Where is the parser cache location?"
    assert "lives in redis" in stocked.recall(question)
    stocked.learn("s1", {"Parser Cache Disk": "The parser cache lives on local disk."})
    stocked.agam("supersede", "parser-cache-location", "parser-cache-disk", "--reason", "moved")
    context = stocked.recall(question)
    assert "lives on local disk" in context
    assert "lives in redis" not in context


def test_obsolete_fact_is_not_recalled(stocked):
    question = "What are the gateway timeout limit and the parser cache location?"
    assert "after 40 seconds" in stocked.recall(question)
    stocked.agam("obsolete", "gateway-timeout-limit", "--reason", "removed")
    context = stocked.recall(question)
    assert "lives in redis" in context
    assert "after 40 seconds" not in context


# 2. Changed decision

@pytest.mark.parametrize("sessions", [("s1", "s1", "s1"), ("s1", "s2", "s3")])
def test_newest_decision_on_a_work_item_is_current(memory, sessions):
    previous = None
    for session, choice in zip(sessions, ("Use redis", "Use disk", "Use redis")):
        event = memory.note("decision", choice, "--work", "PR-9", session=session)["event_id"]
        records = memory.ask("Please continue PR-9")
        assert _decisions(records) == [choice]
        # The change is visible: the current decision names the one it replaced.
        assert [r["supersedes"] for r in records if r["event_id"] == event] == [previous]
        previous = event


def test_restated_fact_follows_each_change(memory):
    for number, (store, other) in enumerate((("redis", "disk"), ("disk", "redis"), ("redis", "disk"))):
        memory.learn(f"s{number}", {"Parser Cache Location": f"The parser cache uses {store}."})
        context = memory.recall("Where is the parser cache location?")
        assert f"uses {store}" in context
        assert f"uses {other}" not in context


def test_fact_replaced_by_name_can_become_current_again(memory):
    question = "Should the ledger use postgres or use sqlite?"
    memory.learn("s1", {"Use Postgres": "The ledger is in postgres."})
    memory.learn("s2", {"Use Sqlite": "The ledger is in sqlite."}, obsolete=["use-postgres"])
    between = memory.recall(question)
    if "is in sqlite" not in between or "is in postgres" in between:
        pytest.fail("the first change was not applied")
    memory.learn("s3", {"Use Postgres": "The ledger is in postgres."}, obsolete=["use-sqlite"])
    context = memory.recall(question)
    if "is in sqlite" in context:
        pytest.fail("the second change was not applied")
    assert "is in postgres" in context


@pytest.mark.parametrize("operator_first", [True, False])
def test_proposals_never_reopen_a_user_closure(memory, operator_first):
    memory.learn("s1", {"Use Postgres": "Use postgres for the ledger."})
    if operator_first:
        memory.agam("obsolete", "use-postgres")
    memory.learn("s2", {"Use Disk": "Use local disk."}, obsolete=["use-postgres"])
    if not operator_first:
        memory.agam("obsolete", "use-postgres")
    memory.learn("s3", {"Use Postgres": "Use postgres for the ledger."})
    assert "use-postgres" not in memory.recall("Should I use postgres?")


# 3. Failed approach

def test_explicit_failure_warns_once_on_the_matching_command(memory):
    memory.note("failure", "parallel tests", "--reason", "shared port", "--command", "pytest -n 8",
                "--work", "PR-9", session="s1")
    assert memory.before_command("reader", "pytest -q") == ""
    assert "shared port" in memory.before_command("reader", "pytest -n 8 tests")
    assert memory.before_command("reader", "pytest -n 8 tests") == ""
    assert "shared port" in memory.before_command("another", "pytest -n 8 tests")


def test_observed_failure_alone_does_not_warn(memory):
    memory.hook("claude", "PostToolUseFailure", "s1", tool_name="Bash",
                tool_input={"command": "make deploy"}, error="Exit code 2")
    listed = json.loads(memory.agam("history", "failures", *memory._scope("claude", "s1")))
    assert ["make deploy" in record["text"] for record in listed] == [True]
    assert memory.before_command("reader", "make deploy") == ""
    memory.note("failure", "deploy by hand", "--reason", "no credentials", "--command", "make deploy",
                "--work", "PR-9", session="s2")
    assert "no credentials" in memory.before_command("reader", "make deploy")


# 4. Missing information

def test_question_about_an_unknown_subject_gets_no_fact(stocked):
    for question in ("What is the billing retention window?", "Who approves vacation requests?"):
        assert stocked.recall(question) == ""
    assert "after 40 seconds" in stocked.recall("What is the gateway timeout?")


def test_shared_everyday_word_does_not_recall_an_unrelated_fact(stocked):
    if "lives in redis" not in stocked.recall("What is the parser cache location?"):
        pytest.fail("the fact cannot be recalled at all")
    assert stocked.recall("What is the kafka cluster location?") == ""
    assert stocked.recall("What is the kafka partition limit?") == ""
    assert "lives in redis" in stocked.recall("parser-cache-location")


# 5. Unrelated prompt

def test_ordinary_chat_gets_no_recall(stocked):
    for prompt in ("Thanks, that looks good to me", "Good morning, tell me a joke about cats",
                   "Give me 40 seconds, I will be right back"):
        assert stocked.recall(prompt) == ""
    assert "after 40 seconds" in stocked.recall("Remind me of the gateway timeout limit")


# 6. Withdrawn source

def test_withdrawn_session_closes_only_its_own_facts(stocked):
    question = "Tell me about only here zebra, shared giraffe and quokkajs"
    own = {"Only Here Zebra": "Zebra came from one session."}
    shared = {"Shared Giraffe": "Giraffe came from two sessions."}
    work = "Work in /workspaces/coding/zephyr and run npm install quokkajs"
    stocked.learn("gone", {**own, **shared})
    stocked.learn("kept", shared)
    stocked.stop("gone", work)
    stocked.turn("gone", 1, "The withdrawn prompt", "The withdrawn reply")
    stocked.turn("kept", 1, "The kept prompt", "The kept reply")
    context = stocked.recall(question)
    assert all(text in context for text in ("Zebra came", "Giraffe came", "npm package quokkajs"))
    assert {"The withdrawn prompt", "The kept prompt"} <= set(_texts(stocked.ask("Which prompt?")))

    def only_shared():
        context = stocked.recall(question)
        assert "Giraffe came" in context
        assert "Zebra came" not in context
        assert "npm package quokkajs" not in context

    stocked.note("retract", session="gone")
    only_shared()
    texts = _texts(stocked.ask("Which prompt?"))
    assert "The kept prompt" in texts
    assert not any("withdrawn" in text for text in texts)

    assert stocked.learn("gone", own)["refused"] == "source-withdrawn"
    stocked.stop("gone", work)
    stocked.refresh()
    only_shared()

    # The same late batch from another session is accepted, so the refusal is about the source.
    stocked.learn("later", own)
    stocked.stop("later", work)
    context = stocked.recall(question)
    assert "Zebra came" in context
    assert "npm package quokkajs" in context


def test_shared_fact_drops_the_wording_of_a_withdrawn_session(memory):
    question = "Where is the parser cache location?"
    memory.learn("kept", {"Parser Cache Location": "The parser cache lives in redis."})
    memory.learn("gone", {"Parser Cache Location": "The parser cache lives on local disk."})
    memory.agam("kg", "retract", "--agent", "claude", "--session", "gone")
    context = memory.recall(question)
    if "parser-cache-location" not in context:
        pytest.fail("the shared fact was closed")
    assert "lives on local disk" not in context
    assert "lives in redis" in context
    with sqlite3.connect(memory.kg) as db:
        for table in ("entities_fts", "entities_fts_v2"):
            assert not db.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH 'disk'").fetchall()
            assert db.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH 'redis'").fetchone()


# 7. Forked session

def test_forked_session_repeats_nothing_and_adds_its_own_turns(memory):
    copied = [("Plan the gateway", "Gateway plan is ready"), ("Check the gateway limit", "Gateway limit is 40")]
    for session in ("original", "fork"):
        for number, (prompt, reply) in enumerate(copied):
            memory.turn(session, number, prompt, reply)
    memory.turn("fork", 2, "Count the gateway retries", "Gateway retries are 7")
    texts = _texts(memory.ask("What do we know about the gateway?"))
    for text in (*itertools.chain(*copied), "Count the gateway retries", "Gateway retries are 7"):
        assert texts.count(text) == 1


def test_sessions_that_only_start_alike_are_not_forks(memory):
    for session, limit in (("first", 40), ("second", 50)):
        memory.turn(session, 0, "Plan the gateway", f"Gateway limit is {limit}")
    texts = _texts(memory.ask("What do we know about the gateway?"))
    assert texts.count("Plan the gateway") == 2
    assert {"Gateway limit is 40", "Gateway limit is 50"} <= set(texts)


# 8. Conflicting evidence

def test_conflicting_sessions_are_both_quoted_with_their_source(memory):
    def quota():
        return {(r["source_agent"], r["session_id"], r["text"])
                for r in memory.ask("What is the staging quota?") if "quota is" in r["text"]}

    high = ("claude", "s1", "The staging quota is 90")
    low = ("codex", "s2", "The staging quota is 50")
    for agent, session, text in (high, low):
        memory.hook(agent, "UserPromptSubmit", session, prompt=text)
    assert quota() == {high, low}
    memory.note("retract", session="s2", agent="codex")
    assert quota() == {high}


def test_conflicting_facts_are_both_recalled_with_their_source(memory):
    memory.learn("s1", {"Staging Quota High": "The staging quota is 90."})
    memory.learn("s2", {"Staging Quota Low": "The staging quota is 50."}, agent="codex")
    context = memory.recall("What is the staging quota?")
    for text in ("quota is 90", "quota is 50", "staging-quota-high.source-agent = claude",
                 "staging-quota-low.source-agent = codex"):
        assert text in context
    memory.agam("obsolete", "staging-quota-low", "--reason", "wrong")
    context = memory.recall("What is the staging quota?")
    assert "quota is 90" in context
    assert "quota is 50" not in context


def test_conflict_under_one_fact_name_is_not_settled_silently(memory):
    memory.learn("s1", {"Staging Quota": "The staging quota is 90."})
    memory.learn("s2", {"Staging Quota": "The staging quota is 50."}, agent="codex")
    context = memory.recall("What is the staging quota?")
    if "quota is 50" not in context:
        pytest.fail("the newer fact was not recalled")
    assert "claude: The staging quota is 90" in context
    assert "codex: The staging quota is 50" in context
    assert "Conflicting statements" in context
    memory.agam("kg", "entity", "shipyard", "project", "Release management")
    memory.agam("kg", "relate", "shipyard", "uses", "staging-quota")
    linked = memory.recall("What is shipyard?")
    assert "Conflicting statements" in linked
    assert "quota is 90" in linked and "quota is 50" in linked
    memory.agam("kg", "retract", "--agent", "codex", "--session", "s2")
    context = memory.recall("What is the staging quota?")
    assert "quota is 90" in context and "quota is 50" not in context
    assert "Conflicting statements" not in context and "source-agent = claude" in context


def test_consecutive_retractions_restore_prior_statements_and_the_manual_original(memory):
    memory.agam("kg", "entity", "staging-quota", "lesson", "Original manual quota")
    for session, description in (("s1", "First quota"), ("s2", "Next quota"), ("s3", "Last quota")):
        memory.learn(session, {"Staging Quota": description})
    for session, expected in (("s3", "Next quota"), ("s2", "First quota"), ("s1", "Original manual quota")):
        memory.agam("kg", "retract", "--agent", "claude", "--session", session)
        assert expected in memory.recall("What is the staging quota?")


def test_retraction_restores_manual_metadata_and_preserves_later_edits(memory):
    memory.agam("kg", "entity", "staging-quota", "lesson", "Manual quota")
    memory.agam("kg", "prop", "staging-quota", "severity", "high")
    memory.agam("kg", "prop", "staging-quota", "source-agent", "operator")
    memory.learn("first", {"Staging Quota": "First quota"})
    memory.agam("kg", "retract", "--agent", "claude", "--session", "first")
    context = memory.recall("What is the staging quota?")
    assert "severity = high" in context and "source-agent = operator" in context
    memory.learn("second", {"Staging Quota": "Next quota"})
    memory.agam("kg", "prop", "staging-quota", "severity", "critical")
    memory.agam("kg", "retract", "--agent", "claude", "--session", "second")
    assert "severity = critical" in memory.recall("What is the staging quota?")


# 9. Consolidation

def test_consolidation_lists_candidates_and_changes_nothing(stocked):
    old = ("zephyr", "ledger-storage", "gateway-timeout-limit")
    # No command writes in the past, so age these facts directly.
    with sqlite3.connect(stocked.kg) as db:
        db.executemany("UPDATE entities SET updated='2020-01-01T00:00:00+00:00' WHERE name=?",
                       [(name,) for name in old])

    def state():
        with sqlite3.connect(stocked.kg) as db:
            return list(db.iterdump()), {p: p.read_text() for p in stocked.home.glob("*.md")}

    before = state()
    duplicates, unstated = stocked.agam("kg", "consolidate").split("Not stated again")
    assert state() == before
    assert "badge-printer-queue" in duplicates
    assert "printer-badge-queue" in duplicates
    assert "parser-cache-location" not in duplicates
    assert "zephyr [project] last stated 2020-01-01" in unstated
    assert "claude:seed-3" in unstated
    for name in ("leftpadder", "ledger-storage", "gateway-timeout-limit"):
        assert name not in unstated


# 10. Work item across agents

def _hand_off(memory, detail=""):
    """Claude hands off PR-41 and learns the answer to its question; later work buries both."""
    handoff = memory.note("handoff", "--work", "PR-41", "--state", "parser built", "--next", "ship it",
                          "--open", "Which launch date?", session="author")["event_id"]
    memory.hook("claude", "UserPromptSubmit", "later", prompt="The launch date is Friday")
    # Newer work with similar names, so that neither recency nor the word "PR" delivers the handoff.
    for work in ("OPS-1", "OPS-2"):
        memory.note("handoff", "--work", work, "--state", "done", "--next", "none", session="other")
    for number in range(4):
        memory.turn("other", number, f"Tidy PR {number}{detail}", f"PR {number} tidied{detail}")

    def received(prompt):
        records = memory.ask(prompt)
        if not records:
            pytest.fail("the prompt received no history")
        return (handoff in [r["event_id"] for r in records],
                [r.get("text") for r in records if r.get("possible_answer_to") == handoff])

    return received


def test_handoff_reaches_another_agent_under_the_new_name(memory):
    received = _hand_off(memory)
    assert received("Resume PR-42") == (False, [])
    memory.alias("PR-41", "PR-42")
    assert received("Resume PR-42") == (True, ["The launch date is Friday"])
    assert received("Resume PR-77") == (False, [])


def test_answer_survives_turns_of_ordinary_length(memory):
    received = _hand_off(memory, detail=" and describe each step of the finished work" * 12)
    memory.alias("PR-41", "PR-42")
    handed_off, answers = received("Resume PR-42")
    if not handed_off:
        pytest.fail("the handoff itself is missing")
    assert answers == ["The launch date is Friday"]
