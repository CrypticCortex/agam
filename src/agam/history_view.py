"""One read-only, policy-checked snapshot for all queries in a recall packet."""

from __future__ import annotations

import re
from contextlib import contextmanager, closing

if __package__:
    from . import conversations as store
else:
    import conversations as store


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

    def cited_sources(self, event_ids):
        """Map citation IDs to the reader's actual sources, without reading bodies."""
        ids = list(dict.fromkeys(event_ids))[:100]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.db.execute(f"SELECT event_id,source_id FROM events WHERE event_id IN ({marks})", ids)
        return {event: source for event, source in rows if source in self.sources}

    def search(self, *, query="", limit=12, project="", exclude_session="", event_id="", work="", kind=""):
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
        select = "e.*"
        tables = "events e"
        if self.indexed:
            select += ",n.kind,n.work,n.previous"
            if work or kind:
                tables = "work_notes n JOIN events e ON n.seq=e.seq AND n.source_id=e.source_id"
                where.append("n.current=1")
                if work:
                    where.append("n.work=?")
                    params.append(work.casefold())
                if kind:
                    where.append("n.kind=?")
                    params.append(kind)
            else:
                tables += " LEFT JOIN work_notes n ON n.seq=e.seq"
                where.append("(n.seq IS NULL OR n.current=1)")
        if event_id:
            where.append("e.event_id=?")
            params.append(event_id)
        if exclude_session:
            where.append("NOT(e.source_agent=? AND e.session_id=?)")
            params.extend((self.agent, exclude_session))
        tokens = [] if event_id else re.findall(r"\w+", str(query))[:16]
        order = "e.seq DESC"
        if tokens:
            tables += " JOIN events_fts ON e.seq=events_fts.rowid"
            where.append("events_fts MATCH ?")
            params.append(" OR ".join('"' + token + '"' for token in tokens))
            order = "bm25(events_fts),e.seq DESC"
        sql = f"SELECT {select} FROM {tables} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        params.append(max(1, min(int(limit), 50)))
        result = []
        for row in self.db.execute(sql, params):
            record = dict(row)
            if self.indexed:
                previous = record.pop("previous")
                if previous:
                    record["supersedes"] = previous
                if not record["kind"]:
                    del record["kind"], record["work"]
            result.append(record)
        return result
