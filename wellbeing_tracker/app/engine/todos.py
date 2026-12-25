"""To-do lists (engine)
For: keeping Home Assistant to-do lists of supplies to buy and doses to take in step.
Remember: these lists live in Home Assistant, where every account can see them."""

from __future__ import annotations

from datetime import datetime
import json
from ..schedule import describe_time
from ..schedule import person_settings
from .basics import Outbox, iso, log, parse


class TodosPart:
    async def clear_todos(self) -> None:
        """Take every item Wellbeing put on a to-do list off it, and forget them: for handing over to Stimworld."""
        with self.db.connect() as conn:
            doses = conn.execute("SELECT todo_list, uid, summary FROM dose_todos").fetchall()
            supplies = conn.execute("SELECT todo_list, summary FROM supply_todos WHERE dismissed = 0").fetchall()
        for r in doses:
            await self.ha.call_service("todo", "remove_item", {"entity_id": r["todo_list"], "item": r["uid"] or r["summary"]})
        for r in supplies:
            await self.ha.call_service("todo", "remove_item", {"entity_id": r["todo_list"], "item": r["summary"]})
        with self.db.connect() as conn:
            conn.execute("DELETE FROM dose_todos")
            conn.execute("DELETE FROM supply_todos")

    def _supply_todos(self, conn, now: datetime, out: Outbox, seen: dict[str, list[dict]] | None = None) -> None:
        """Keep refills and new scripts on the person's to-do list: added when a warning starts,
        moved when its date changes, ticked off when it clears (a refill logged, a new script).
        One taken off the list by hand stays off until the warning clears or changes."""
        seen = seen or {}
        today = self._local_today(now)
        lists = {r["user_id"]: person_settings(json.loads(r["settings"])).get("todo_list")
                 for r in conn.execute("SELECT user_id, settings FROM person_settings")}
        rows = conn.execute(
            "SELECT t.*, s.settings AS supply FROM trackers t JOIN supplies s ON s.tracker_id = t.id"
        ).fetchall()
        wanted: dict[tuple[int, str], dict] = {}
        for r in rows:
            todo_list = lists.get(r["user_id"])
            if not todo_list or r["hidden"] or not json.loads(r["supply"]).get("enabled"):
                continue
            tracker = {**dict(r), "config": json.loads(r["config"] or "{}")}
            st = self._supply_view(conn, tracker, now)["status"]
            kinds = {a["kind"] for a in st["alerts"]}
            left = f"{st['stock']:g} {st['word']} left" + (f", runs out {st['runs_out_text']}" if st["runs_out_text"] else "")
            if kinds & {"low", "out"}:
                due = st["refill_from"] or (today.isoformat() if "out" in kinds else st["runs_out"])
                wanted[(r["id"], "refill")] = {"list": todo_list, "user_id": r["user_id"], "due": due,
                                               "summary": self.TODO_TITLES["refill"].format(name=r["name"]),
                                               "description": f"{left}. From Wellbeing.{self.open_line()}"}
            if "script" in kinds:
                due = max(st["script_by"], today.isoformat()) if st["script_by"] else today.isoformat()
                wanted[(r["id"], "script")] = {"list": todo_list, "user_id": r["user_id"], "due": due,
                                               "summary": self.TODO_TITLES["script"].format(name=r["name"]),
                                               "description": f"New script needed by {st['script_by_text'] or 'now'}. {left}. From Wellbeing.{self.open_line()}"}
        have = {(x["tracker_id"], x["kind"]): dict(x) for x in conn.execute("SELECT * FROM supply_todos")}
        for key, was in have.items():
            items = seen.get(was["todo_list"])
            if (not was["dismissed"] and items is not None and now - parse(was["added_at"]) >= self.GRACE
                    and not any(i.get("summary") == was["summary"] for i in items)):
                # taken off the list by hand (closed in Stimworld, say): leave it off for now
                conn.execute("UPDATE supply_todos SET dismissed = 1 WHERE tracker_id = ? AND kind = ?", key)
                was["dismissed"] = 1
            if key not in wanted or wanted[key]["list"] != was["todo_list"]:
                # dealt with (or the list changed): tick it off where it was
                if not was["dismissed"]:
                    out.add("todo", was["todo_list"], "update_item", {"item": was["summary"], "status": "completed"})
                conn.execute("DELETE FROM supply_todos WHERE tracker_id = ? AND kind = ?", key)
        for key, w in wanted.items():
            was = have.get(key)
            if was and was["todo_list"] == w["list"]:
                if was["dismissed"]:
                    continue
                if (w["due"] or None) != (was["due"] or None) or w["description"] != was.get("description"):
                    out.add("todo", w["list"], "update_item", {"item": was["summary"], "due_date": w["due"],
                                                               "description": w["description"]})
                    conn.execute("UPDATE supply_todos SET due = ?, description = ? WHERE tracker_id = ? AND kind = ?",
                                 (w["due"], w["description"], *key))
                continue
            out.add("todo", w["list"], "add_item", {"item": w["summary"], "due_date": w["due"],
                                                    "description": w["description"]})
            conn.execute("INSERT OR REPLACE INTO supply_todos (tracker_id, kind, todo_list, summary, due, added_at, description) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (*key, w["list"], w["summary"], w["due"], iso(now), w["description"]))

    async def _read_dose_lists(self) -> dict[str, list[dict]]:
        """The to-do lists that have doses on them, as they stand now (to see which were ticked off)."""
        if not hasattr(self.ha, "get_todo_items"):
            return {}
        with self.db.connect() as conn:
            lists = [r[0] for r in conn.execute(
                "SELECT todo_list FROM dose_todos UNION SELECT todo_list FROM supply_todos")]
        seen = {}
        for entity in lists:
            try:
                items = await self.ha.get_todo_items(entity)
            except Exception:
                log.exception("Reading %s failed", entity)
                items = None
            if items is not None:
                seen[entity] = items
        return seen

    def _dose_todos(self, conn, now: datetime, out: Outbox, seen: dict[str, list[dict]]) -> None:
        """Medication doses that are due go on the person's to-do list as "Take X (8am)", due at that
        time. Ticking one off there (or in Stimworld, which shows the list) logs it as taken. Answering
        it here ticks it off the list (taken) or takes it off (skipped, missed)."""
        rows = {r["dose_id"]: dict(r) for r in conn.execute("SELECT * FROM dose_todos")}
        gone: set[int] = set()
        # what the list says: learn each item's id, and log the ones ticked off
        for dose_id, row in rows.items():
            items = seen.get(row["todo_list"])
            if items is None:
                continue
            if not row["uid"]:
                claimed = {r["uid"] for r in rows.values() if r["uid"]}
                match = next((i for i in items if i.get("summary") == row["summary"] and i.get("status") == "needs_action"
                              and i.get("uid") and i["uid"] not in claimed), None)
                if match:
                    row["uid"] = match["uid"]
                    conn.execute("UPDATE dose_todos SET uid = ? WHERE dose_id = ?", (match["uid"], dose_id))
                continue
            item = next((i for i in items if i.get("uid") == row["uid"]), None)
            if item is None:
                # taken off the list (closed in Stimworld, say): skipped, not taken
                dose = conn.execute("SELECT * FROM doses WHERE id = ?", (dose_id,)).fetchone()
                if dose and dose["status"] in ("due", "scheduled"):
                    info = self._resolve(conn, dose, "skipped", now, "todo", None, out)
                    out.add("event", dose["user_id"], dose["reminder_id"], "skipped", [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
                conn.execute("DELETE FROM dose_todos WHERE dose_id = ?", (dose_id,))
                gone.add(dose_id)
                continue
            if item and item.get("status") == "completed":
                dose = conn.execute("SELECT * FROM doses WHERE id = ?", (dose_id,)).fetchone()
                if dose and dose["status"] in ("due", "scheduled"):
                    info = self._resolve(conn, dose, "taken", now, "todo", None, out)
                    out.add("event", dose["user_id"], dose["reminder_id"], "taken", [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
        # what should be on it
        lists = {}
        for r in conn.execute("SELECT user_id, settings FROM person_settings"):
            p = person_settings(json.loads(r["settings"]))
            if p.get("todo_list") and p.get("todo_doses"):
                lists[r["user_id"]] = p["todo_list"]
        wanted: dict[int, dict] = {}
        for d in conn.execute(
            "SELECT d.* FROM doses d JOIN trackers t ON t.id = d.tracker_id "
            "WHERE d.status = 'due' AND t.kind = 'medication' AND t.hidden = 0"
        ).fetchall():
            todo_list = lists.get(d["user_id"])
            if not todo_list:
                continue
            info = self._dose_info(conn, d)
            due = parse(d["due_at"]).astimezone(self.tz)
            notes = " ".join(x for x in (info["amount"] and f"{info['amount']}.", info["notes"]) if x)
            wanted[d["id"]] = {"list": todo_list, "summary": f"Take {info['name']} ({describe_time(d['local_time'])})",
                               "due": due.strftime("%Y-%m-%d %H:%M:%S"),
                               "description": f"{notes + ' ' if notes else ''}From Wellbeing. Tick it off to log it as taken, "
                                              f"or close it to skip it.{self.open_line()}"}
        for dose_id in gone:
            rows.pop(dose_id, None)
        for dose_id, row in rows.items():
            w = wanted.get(dose_id)
            if w and w["list"] == row["todo_list"]:
                continue
            dose = conn.execute("SELECT status FROM doses WHERE id = ?", (dose_id,)).fetchone()
            item = row["uid"] or row["summary"]
            if dose and dose["status"] == "taken":
                out.add("todo", row["todo_list"], "update_item", {"item": item, "status": "completed"})
            else:  # skipped, missed, or the list changed: not something done, so off the list
                out.add("todo", row["todo_list"], "remove_item", {"item": item})
            conn.execute("DELETE FROM dose_todos WHERE dose_id = ?", (dose_id,))
        for dose_id, w in wanted.items():
            if dose_id in rows and rows[dose_id]["todo_list"] == w["list"]:
                continue
            out.add("todo", w["list"], "add_item", {"item": w["summary"], "due_datetime": w["due"],
                                                    "description": w["description"]})
            conn.execute("INSERT OR REPLACE INTO dose_todos (dose_id, todo_list, summary, uid, added_at) "
                         "VALUES (?, ?, ?, NULL, ?)", (dose_id, w["list"], w["summary"], iso(now)))
