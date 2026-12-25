"""One person's data, for the move into Stimworld: every row that belongs to them, and the schema to
put it in; and putting it back when Stimworld hands it back. Only the companion key reaches it (see
main.py's middleware)."""

from __future__ import annotations

import sqlite3

from .db import Database, NotFound

# Tables found from the person's trackers or doses rather than their own user_id column.
BY_TRACKER = ("sleep_records", "sleep_trims", "supply_alerts", "supply_todos")
BY_DOSE = ("dose_todos",)


def export_person(db: Database, user_id: str) -> dict:
    with db.connect() as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
            raise NotFound("No such person in Wellbeing")
        names = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        schema = [r["sql"] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name")]
        trackers = [r["id"] for r in conn.execute("SELECT id FROM trackers WHERE user_id = ?", (user_id,))]
        doses = [r["id"] for r in conn.execute("SELECT id FROM doses WHERE user_id = ?", (user_id,))]
        tables: dict[str, list[dict]] = {}
        for name in names:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({name})")}
            if name == "users":
                rows = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            elif "user_id" in cols:
                rows = conn.execute(f"SELECT * FROM {name} WHERE user_id = ?", (user_id,))
            elif name in BY_TRACKER:
                rows = _within(conn, name, "tracker_id", trackers)
            elif name in BY_DOSE:
                rows = _within(conn, name, "dose_id", doses)
            else:
                raise RuntimeError(f"Don't know whose rows {name} holds")  # a new table must be placed above
            tables[name] = [dict(r) for r in rows]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    return {"user_version": version, "schema": schema, "tables": tables}


def _within(conn, table: str, column: str, ids: list[int]):
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return conn.execute(f"SELECT * FROM {table} WHERE {column} IN ({marks})", ids)


# Wellbeing removed these to-do items from Home Assistant when it handed over, so they don't come back.
NOT_TAKEN_BACK = ("dose_todos", "supply_todos")


def import_person(conn, user_id: str, data: dict) -> dict[str, int]:
    """Replace one person's rows with Stimworld's, in one transaction. Other people's rows stay."""
    tables = data.get("tables") or {}
    if [u.get("id") for u in tables.get("users") or []] != [user_id]:
        raise ValueError("That isn't this person's log")
    conn.row_factory = sqlite3.Row
    known = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    trackers = [r["id"] for r in conn.execute("SELECT id FROM trackers WHERE user_id = ?", (user_id,))]
    doses = [r["id"] for r in conn.execute("SELECT id FROM doses WHERE user_id = ?", (user_id,))]
    conn.execute("PRAGMA foreign_keys = OFF")
    counts: dict[str, int] = {}
    for name in sorted(known - {"sqlite_sequence"}):
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({name})")]
        if name == "users":
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        elif "user_id" in cols:
            conn.execute(f"DELETE FROM {name} WHERE user_id = ?", (user_id,))
        elif name in BY_TRACKER or name in BY_DOSE:
            column, ids = ("tracker_id", trackers) if name in BY_TRACKER else ("dose_id", doses)
            if ids:
                conn.execute(f"DELETE FROM {name} WHERE {column} IN ({','.join('?' * len(ids))})", ids)
        else:
            raise RuntimeError(f"Don't know whose rows {name} holds")
        rows = [] if name in NOT_TAKEN_BACK else tables.get(name) or []
        for row in rows:
            keys = [k for k in row if k in cols]
            conn.execute(f"INSERT INTO {name} ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                         [row[k] for k in keys])
        counts[name] = len(rows)
    conn.execute("PRAGMA foreign_keys = ON")
    return counts
