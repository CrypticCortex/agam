"""One read-only, policy-checked snapshot for all queries in a recall packet."""

from __future__ import annotations

import re
from contextlib import contextmanager, closing

if __package__:
    from . import conversations as store, work_memory
else:
    import conversations as store
    import work_memory


# Only conspicuous numeric ticket references count in otherwise unstructured replies.
_TICKET = re.compile(r"(?<![\w-])[a-zA-Z][a-zA-Z0-9_.-]{0,60}[-_]\d+(?![\w-])")


@contextmanager
def reader(root, agent, policy):
    if not isinstance(agent, str) or not policy or not policy["agents"].get(agent, {}).get("recall"):
        raise ValueError("recall_disabled")
    name = policy["agents"][agent]["profile"]
    profile = policy["profiles"][name]
    if agent not in profile["readers"] or not profile["sources"]:
        raise ValueError("reader_denied")
    with closing(store._connect(store._path(root, "authorized", name, "history.sqlite"))) as db:
        db.execute("BEGIN")
        if store._meta(db, "policy", "") != store._digest(policy) or store._meta(db, "profile", "") != name:
            raise ValueError("history_policy_mismatch")
        yield HistoryView(db, agent, profile["sources"])
        if store.load_policy(root) != policy:
            raise ValueError("continuity_policy_changed")


class HistoryView:
    def __init__(self, db, agent, sources):
        self.db, self.agent, self.sources = db, agent, sources
        # Existing views stay readable before the next publication adds the index.
        self.indexed = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_notes'"
        ).fetchone())
        self.complete = int(store._meta(db, "index_version")) >= work_memory.RUN_INDEX_VERSION

    def cited_sources(self, event_ids):
        """Map citation IDs to the reader's actual sources, without reading bodies."""
        ids = list(dict.fromkeys(event_ids))[:100]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        current = "LEFT JOIN work_notes n ON n.seq=e.seq" if self.indexed else ""
        active = "AND (n.seq IS NULL OR n.current=1)" if self.indexed else ""
        rows = self.db.execute(
            f"SELECT e.event_id,e.source_id FROM events e {current} WHERE e.event_id IN ({marks}) {active} "
            "AND e.text<>? AND NOT EXISTS (SELECT 1 FROM events v WHERE v.message_key=e.message_key AND v.seq>e.seq)",
            [*ids, store.WITHDRAWN])
        return {event: source for event, source in rows if source in self.sources}

    def named_work(self, text, *, project):
        """The first known work item that ``text`` names, or an empty string.

        A key made only of letters is skipped, because it can be an ordinary word.
        """
        if not self.indexed or project not in self.sources:
            return ""
        keys = [key.rstrip("._-").casefold() for key in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]*", str(text)[:65536])]
        keys = [key for key in dict.fromkeys(keys) if work_memory.WORK.fullmatch(key) and not key.isalpha()][:100]
        marks = ",".join("?" for _ in keys)
        known = {row[0] for row in self.db.execute(
            f"SELECT work FROM work_notes WHERE source_id=? AND current=1 AND work IN ({marks})", (project, *keys))}
        if self.complete:
            known.update(row[0] for row in self.db.execute(
                f"SELECT a.successor FROM work_aliases a JOIN work_notes n ON n.seq=a.seq AND n.current=1 "
                f"WHERE a.source_id=? AND a.successor IN ({marks})", (project, *keys)))
        return next((key for key in keys if key in known), "")

    def _answer_filter(self, project, work):
        """Reject other tickets before ranking. The query already scopes structured notes."""
        allowed = {work.casefold()}
        if self.complete:
            allowed.update(row[0] for row in self.db.execute(
                "SELECT a.work FROM work_aliases a JOIN work_notes n ON n.seq=a.seq AND n.current=1 "
                "WHERE a.source_id=? AND a.successor=?", (project, work.casefold())))

        def compatible(text):
            return len(text) <= 65536 and all(m[0].casefold() in allowed for m in _TICKET.finditer(text))

        self.db.create_function("compatible_answer", 1, compatible)
        return "(n.seq IS NOT NULL OR compatible_answer(e.text))"

    def timeline(self, project, work, *, limit=12, before=0):
        """Inspect past work slots, never old edits to messages, withdrawn text or review drafts."""
        if not self.complete or project not in self.sources or not work_memory.WORK.fullmatch(work):
            return []
        rows = self.db.execute(f"""
            SELECT e.seq,e.event_id,e.source_id,e.source_agent,e.session_id,e.recorded_at,e.text,
                   n.kind,n.work,n.current,n.previous
            FROM work_notes n JOIN events e ON n.seq=e.seq AND n.source_id=e.source_id
            WHERE n.source_id=? AND n.work=? AND n.kind NOT IN ('conflict','import-review','withdrawn-review')
              AND (?=0 OR e.seq<?) AND e.text<>?
              AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.message_key=e.message_key AND newer.seq>e.seq)
              AND NOT {work_memory.COPIED.format(seq='e.seq')}
            ORDER BY e.seq DESC LIMIT ?""",
            (project, work.casefold(), before, before, store.WITHDRAWN, max(1, min(limit, 100))))
        events = [dict(r) for r in rows]
        present = {r["event_id"] for r in events}
        for row in events:
            row["current"] = bool(row["current"])
            parent = row.pop("previous")
            if parent in present:
                row["supersedes"] = parent
            # A reference on a surviving note must not reveal a withdrawn event.
            row["text"] = "\n".join(line for line in row["text"].splitlines()
                                    if not line.startswith(("Based on: ", "Resolves: "))
                                    or line.partition(": ")[2] in present)
        return list(reversed(events))

    def adjacent_reply(self, handoff, *, project, exclude_session, work):
        """Only accept the immediate next message of this exact conversation."""
        if handoff["source_id"] != project:
            return None
        writer = (handoff["source_agent"], handoff["session_id"])
        row = self.db.execute(
            "SELECT seq FROM events WHERE source_id=? AND source_agent=? AND session_id=? AND seq>? "
            "ORDER BY seq LIMIT 1", (project, *writer, handoff["seq"])).fetchone()
        if row:
            found = self.search(project=project, session=writer, after=handoff["seq"], before=row[0]+1,
                                exclude_session=exclude_session, work=work, include_unkeyed=True, limit=1)
            if found and found[0]["role"] == "user" and not found[0].get("kind"):
                return found[0]
        return None

    def around(self, event_id, radius):
        """Bound the timeline before querying. Never expand a hidden or copied anchor."""
        if not event_id or not 1 <= radius <= 10:
            return []
        anchors = self.search(event_id=event_id, visible_only=True)
        if not anchors:
            return []
        anchor = anchors[0]
        same = dict(project=anchor["source_id"], session=(anchor["source_agent"], anchor["session_id"]),
                    limit=radius)
        prior = self.search(before=anchor["seq"], **same)
        later = self.search(after=anchor["seq"], **same)
        return [*reversed(prior), anchor, *later]

    def search(self, *, query="", limit=12, project="", exclude_session="", event_id="", work="", kind="",
               after=0, line="", observed=False, before=0, session=None, visible_only=False,
               include_unkeyed=False, match_all=False):
        """Return matching current events.

        `after` keeps later events only, `line` keeps notes holding that optional line,
        and `observed` lists observed failures, which every other search leaves out.
        A `limit` of None returns all matches.
        """
        if project and project not in self.sources:
            return []
        if (work or kind) and not self.indexed:
            return []
        sources = [project] if project else self.sources
        where = [
            "NOT EXISTS (SELECT 1 FROM events newer WHERE newer.message_key=e.message_key AND newer.seq>e.seq)",
            "e.source_id IN (" + ",".join("?" for _ in sources) + ")",
            "e.text <> ?",
        ]
        params = [*sources, store.WITHDRAWN]
        select, chosen = "e.*", []
        tables = "events e"
        order = "e.seq DESC"
        if not event_id or visible_only:
            where.append(f"e.turn_id {'' if observed else 'NOT '}GLOB '{work_memory.OBSERVED}*'")
            if observed:
                where.append("e.turn_id " + ("" if observed == "success" else "NOT ") + "GLOB 'observed:success:*'")
        if self.indexed:
            select += ",n.kind,n.work,n.previous"
            if work or kind:
                if include_unkeyed:
                    tables += " LEFT JOIN work_notes n ON n.seq=e.seq AND n.source_id=e.source_id"
                    where.append("(n.seq IS NULL OR n.current=1)")
                    if work:
                        where.append(self._answer_filter(project, work))
                        where.append("(n.seq IS NULL OR n.kind='decision')")
                        where.append("substr(rtrim(e.text, char(10)||char(13)||char(9)||' '), -1) NOT IN ('?', '？')")
                else:
                    tables = "work_notes n JOIN events e ON n.seq=e.seq AND n.source_id=e.source_id"
                    where.append("n.current=1")
                unkeyed = "n.seq IS NULL OR " if include_unkeyed else ""
                if work and self.complete:
                    # Direct predecessors only, so a cycle of aliases cannot loop.
                    alias = """FROM work_aliases a JOIN work_notes c ON c.seq=a.seq AND c.current=1
                               JOIN events ae ON ae.seq=a.seq
                               WHERE a.source_id=n.source_id AND a.work=n.work AND a.successor=?"""
                    select += f",CASE WHEN n.work<>? THEN (SELECT ae.event_id {alias}) END AS via_alias"
                    chosen = [work.casefold()] * 2
                    where.append(f"({unkeyed}n.work=? OR EXISTS(SELECT 1 {alias}))")
                    params.extend(chosen)
                    order = "via_alias IS NOT NULL,e.seq DESC"
                elif work:
                    where.append(f"({unkeyed}n.work=?)")
                    params.append(work.casefold())
                if kind:
                    where.append("n.kind=?")
                    params.append(kind)
            else:
                tables += " LEFT JOIN work_notes n ON n.seq=e.seq"
                where.append("(n.seq IS NULL OR n.current=1)")
            if self.complete and (not event_id or visible_only) and (include_unkeyed or not (work or kind)):
                where.append(f"(n.seq IS NOT NULL OR NOT {work_memory.COPIED.format(seq='e.seq')})")
        if event_id:
            where.append("e.event_id=?")
            params.append(event_id)
        if session:
            where.append("e.source_agent=? AND e.session_id=?")
            params.extend(session)
            if after:
                order = "e.seq ASC"
        if before:
            where.append("e.seq<?")
            params.append(before)
        if after:
            where.append("e.seq>?")
            params.append(after)
        if line:
            where.append("instr(e.text,?)>0")
            params.append(f"\n{line}: ")
        if exclude_session:
            where.append("NOT(e.source_agent=? AND e.session_id=?)")
            params.extend((self.agent, exclude_session))
        tokens = [] if event_id else re.findall(r"\w+", str(query))[:16]
        if tokens:
            tables += " JOIN events_fts ON e.seq=events_fts.rowid"
            where.append("events_fts MATCH ?")
            params.append((" AND " if match_all else " OR ").join('"' + token + '"' for token in tokens))
            order = "bm25(events_fts),e.seq DESC"
        sql = f"SELECT {select} FROM {tables} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        params.append(-1 if limit is None else max(1, min(int(limit), 50)))
        result = []
        for row in self.db.execute(sql, [*chosen, *params]):
            record = dict(row)
            if self.indexed:
                previous = record.pop("previous")
                if previous:
                    record["supersedes"] = previous
                if not record.get("via_alias"):
                    record.pop("via_alias", None)
                if not record["kind"]:
                    del record["kind"], record["work"]
            result.append(record)
        return result
