"""Keep external-content search indexes in step with the graph transaction."""

import sqlite3


def _search_indexes(db):
    # Older installations may have only the first FTS index.
    for table in ("entities_fts", "entities_fts_v2"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            yield table


def index_entity(db, row, *, old=None):
    """Replace a single (id, name, type, description) row in both indexes."""
    for table in _search_indexes(db):
        try:
            if old:
                db.execute(
                    f"INSERT INTO {table}({table},rowid,name,type,description) "
                    "VALUES('delete',?,?,?,?)", tuple(old)
                )
            db.execute(
                f"INSERT INTO {table}(rowid,name,type,description) VALUES(?,?,?,?)",
                tuple(row),
            )
        except sqlite3.DatabaseError as error:
            # Older writers populated only the first FTS index. Deleting terms
            # absent from an external-content index raises SQLITE_CORRUPT_VTAB.
            if error.sqlite_errorcode != sqlite3.SQLITE_CORRUPT_VTAB:
                raise
            db.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")


def sync_fts(db, *, after_id=None):
    """Append new rows cheaply. Rebuild after changing or removing indexed text."""
    for table in _search_indexes(db):
        if after_id is None:
            db.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
        else:
            db.execute(
                f"INSERT INTO {table}(rowid,name,type,description) "
                "SELECT id,name,type,description FROM entities WHERE id > ?",
                (after_id,),
            )
