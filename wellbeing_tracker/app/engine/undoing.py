"""Undo and logged doses (engine)
For: undoing an answer, doses logged another way (the Awake switch, Home Assistant), and today's doses.
Remember: undo works only within UNDO_WINDOW of the answer."""

from __future__ import annotations

from datetime import datetime
import json
from ..schedule import describe_time
from ..schedule import schedule_settings
from .basics import ACTION_PREFIX, Outbox, TOGGLE_ECHO, UNDO_WINDOW, _join, iso, parse


class UndoingPart:
    def _undo_payload(self, rid: int, status: str, infos: list[dict], now: datetime) -> dict:
        names = _join([i["name"] for i in infos])
        at = describe_time(now.astimezone(self.tz).strftime("%H:%M"))
        title = f"{names} taken at {at}" if status == "taken" else f"Skipped {names}"
        return {
            "title": title,
            "message": "Tap Undo if that was a mistake.",
            "data": {
                "tag": f"wbt-undo-{rid}",
                "group": "wellbeing-tracker",
                "channel": "Medication updates",
                "importance": "low",
                "timeout": 60,
                "notification_icon": "mdi:check",
                "actions": [{"action": f"{ACTION_PREFIX}UNDO_{rid}", "title": "Undo"}],
            },
        }

    def _undo(self, conn, r, now: datetime, out: Outbox) -> None:
        out.add("clear", r["user_id"], f"wbt-undo-{r['id']}")
        if not r["answered_at"] or now - parse(r["answered_at"]) > UNDO_WINDOW:
            return
        if r["kind"] == "checkin":
            self._undo_checkin(conn, r, now, out)
            return
        if r["kind"] == "hydration":
            self._undo_hydration(conn, r, now, out)
            return
        if r["kind"] == "gratitude":
            p = json.loads(r["payload"] or "{}")
            if p.get("entry_id"):
                conn.execute("DELETE FROM entries WHERE id = ?", (p["entry_id"],))
            conn.execute("UPDATE reminders SET answered_at = NULL WHERE id = ?", (r["id"],))
            return
        doses = conn.execute(
            "SELECT * FROM doses WHERE reminder_id = ? AND status IN ('taken', 'skipped') AND resolved_at >= ?",
            (r["id"], r["answered_at"]),
        ).fetchall()
        if not doses:
            return
        for d in doses:
            if d["entry_id"] and d["resolved_by"] == "notification":
                conn.execute("DELETE FROM entries WHERE id = ?", (d["entry_id"],))
            if d["status"] == "taken":
                s = self._schedule_for(conn, d["tracker_id"])
                if s["linked_entity"]:
                    out.add("toggle", s["linked_entity"], False)
            conn.execute(
                "UPDATE doses SET status = 'due', entry_id = NULL, reason = NULL, resolved_at = NULL, "
                "resolved_by = NULL WHERE id = ?",
                (d["id"],),
            )
        conn.execute(
            "UPDATE reminders SET status = 'active', next_at = ?, answered_at = NULL, updated_at = ? WHERE id = ?",
            (iso(now), iso(now), r["id"]),
        )
        out.add("event", r["user_id"], r["id"], "undone", [self._dose_info(conn, d) for d in doses])

    async def medication_logged(self, user_id: str, entries: list[dict]) -> None:
        """A medication was logged on the Check-in screen: it answers a due dose, if there is one."""
        async with self.lock:
            now = self.clock()
            out = Outbox()
            with self.db.connect() as conn:
                for e in entries:
                    dose = conn.execute(
                        "SELECT * FROM doses WHERE user_id = ? AND tracker_id = ? AND status = 'due' "
                        "ORDER BY due_at LIMIT 1",
                        (user_id, e["tracker_id"]),
                    ).fetchone()
                    if not dose:
                        continue
                    info = self._resolve(conn, dose, "taken", now, "app", None, out, entry_id=e["id"])
                    out.add("event", user_id, dose["reminder_id"], "taken", [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
            await self._flush(out)

    async def toggle_turned_on(self, entity_id: str) -> None:
        """A linked Home Assistant toggle was switched on outside the app: count it as taken."""
        now = self.clock()
        echo = self._toggle_echo.get(entity_id)
        if echo and now - echo < TOGGLE_ECHO:
            return
        async with self.lock:
            out = Outbox()
            with self.db.connect() as conn:
                rows = conn.execute("SELECT tracker_id, user_id, settings FROM schedules WHERE enabled = 1").fetchall()
                for row in rows:
                    s = schedule_settings(json.loads(row["settings"]))
                    if s["linked_entity"] != entity_id:
                        continue
                    dose = conn.execute(
                        "SELECT * FROM doses WHERE tracker_id = ? AND status = 'due' ORDER BY due_at LIMIT 1",
                        (row["tracker_id"],),
                    ).fetchone()
                    if dose:
                        info = self._resolve(conn, dose, "taken", now, "toggle", None, out)
                        out.add("event", row["user_id"], dose["reminder_id"], "taken", [info])
                        self._rerender(conn, dose["reminder_id"], now, out)
                    else:
                        # Taken before the reminder: log it so the upcoming dose counts it as early.
                        local = now.astimezone(self.tz)
                        conn.execute(
                            """
                            INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, source,
                                                 created_at, updated_at)
                            VALUES (?, ?, ?, ?, 1, 'toggle', ?, ?)
                            """,
                            (row["user_id"], row["tracker_id"], local.date().isoformat(),
                             local.isoformat(timespec="seconds"), iso(now), iso(now)),
                        )
            await self._flush(out)

    def doses_today(self, user_id: str) -> list[dict]:
        now = self.clock()
        today = self._local_today(now).isoformat()
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT d.*, r.status AS reminder_status, r.next_at AS reminder_next, r.kind AS reminder_kind
                FROM doses d LEFT JOIN reminders r ON r.id = d.reminder_id
                WHERE d.user_id = ? AND (d.local_day = ? OR d.status = 'due')
                ORDER BY d.due_at, d.tracker_id
                """,
                (user_id, today),
            ).fetchall()
            out = []
            for d in rows:
                info = self._dose_info(conn, d)
                snoozed_until = None
                if d["status"] == "due" and d["reminder_status"] == "snoozed" and d["reminder_next"]:
                    snoozed_until = parse(d["reminder_next"]).astimezone(self.tz).strftime("%H:%M")
                resolved_local = (
                    parse(d["resolved_at"]).astimezone(self.tz).strftime("%H:%M") if d["resolved_at"] else None
                )
                out.append({
                    **info,
                    "status": d["status"],
                    "entry_id": d["entry_id"],
                    "local_day": d["local_day"],
                    "reason": d["reason"],
                    "resolved_at": resolved_local,
                    "resolved_by": d["resolved_by"],
                    "snoozed_until": snoozed_until,
                    "last_call": d["reminder_kind"] == "last_call",
                })
            return out
