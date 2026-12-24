"""Answers (engine)
For: answering a reminder, from a notification, the screen or Home Assistant: taken, skipped or later.
Remember: a Taken answer adds a log entry, and doses timed from this one count from when it was really taken."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
from ..db import NotFound
from ..trackers import ValidationError
from .basics import Outbox, dose_quantity, iso


class AnswersPart:
    async def answer_reminder(self, rid: int, verb: str, reply: str | None = None, source: str = "notification",
                              taken_at: datetime | None = None) -> None:
        async with self.lock:
            now = self.clock()
            out = Outbox()
            with self.db.connect() as conn:
                r = conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone()
                if not r:
                    return
                if verb == "UNDO":
                    self._undo(conn, r, now, out)
                elif r["status"] not in ("active", "snoozed"):
                    out.add("clear", r["user_id"], self._tag(rid))  # already handled elsewhere
                elif r["kind"] == "checkin":
                    self._answer_checkin(conn, r, verb, now, source, out)
                elif r["kind"] == "hydration":
                    self._answer_hydration(conn, r, verb, now, out)
                elif r["kind"] == "gratitude":
                    self._answer_good_thing(conn, r, verb, reply, now, out)
                elif verb == "SNOOZE" and r["kind"] == "dose":
                    person = self._person_for(conn, r["user_id"])
                    until = now + timedelta(minutes=person["snooze_minutes"])
                    conn.execute(
                        "UPDATE reminders SET status = 'snoozed', next_at = ?, updated_at = ? WHERE id = ?",
                        (iso(until), iso(now), rid),
                    )
                    out.add("clear", r["user_id"], self._tag(rid))
                    out.add("event", r["user_id"], rid, "snoozed", [self._dose_info(conn, d) for d in self._due_doses(conn, rid)])
                elif verb in ("TAKEN", "SKIP"):
                    doses = self._due_doses(conn, rid)
                    status = "taken" if verb == "TAKEN" else "skipped"
                    reason = (reply or "").strip()[:200] or None
                    infos = []
                    for d in doses:
                        infos.append(self._resolve(conn, d, status, now, source, reason, out,
                                                   taken_at=taken_at if verb == "TAKEN" else None))
                    conn.execute("UPDATE reminders SET answered_at = ? WHERE id = ?", (iso(now), rid))
                    self._close(conn, r, now, out)
                    if infos:
                        out.add("event", r["user_id"], rid, status, infos)
                        if source == "notification" and self._person_for(conn, r["user_id"])["undo"]:
                            out.add("notify", r["user_id"], self._undo_payload(rid, status, infos, taken_at or now))
            await self._flush(out)

    def _resolve(self, conn, dose, status: str, now: datetime, source: str, reason: str | None,
                 out: Outbox, entry_id: int | None = None, taken_at: datetime | None = None) -> dict:
        """Mark one dose taken or skipped. Taken doses get a log entry and update linked toggles.
        taken_at: when it was really taken, if earlier than now ("Taken at 8:02am"). Doses timed
        from this one (Dex 7 hours after Vyvanse) count from that time too."""
        when = taken_at or now
        if status == "taken" and entry_id is None:
            local = when.astimezone(self.tz)
            t = conn.execute("SELECT config FROM trackers WHERE id = ?", (dose["tracker_id"],)).fetchone()
            quantity = dose_quantity(json.loads(t["config"]) if t else {}, dose["quantity"])
            cur = conn.execute(
                """
                INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, value_json, note,
                                     source, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                """,
                (dose["user_id"], dose["tracker_id"], local.date().isoformat(),
                 local.isoformat(timespec="seconds"), quantity, source, iso(now), iso(now)),
            )
            entry_id = cur.lastrowid
        conn.execute(
            "UPDATE doses SET status = ?, entry_id = ?, reason = ?, resolved_at = ?, resolved_by = ? WHERE id = ?",
            (status, entry_id if status == "taken" else None, reason, iso(when), source, dose["id"]),
        )
        if status == "taken":
            s = self._schedule_for(conn, dose["tracker_id"])
            if s["linked_entity"] and source != "toggle":
                out.add("toggle", s["linked_entity"], True)
            if s["linked_time_entity"]:
                out.add("set_time", s["linked_time_entity"], when.astimezone(self.tz))
        return self._dose_info(conn, dose)

    async def answer_dose(self, user_id: str, dose_id: int, verb: str, reason: str | None = None) -> None:
        """Answer one dose from the app (Due now card)."""
        if verb not in ("taken", "skip", "snooze"):
            raise ValidationError("Unknown action")
        async with self.lock:
            now = self.clock()
            out = Outbox()
            with self.db.connect() as conn:
                dose = conn.execute(
                    "SELECT * FROM doses WHERE id = ? AND user_id = ?", (dose_id, user_id)
                ).fetchone()
                if not dose:
                    raise NotFound("Dose not found")
                if verb == "snooze":
                    if dose["status"] != "due" or not dose["reminder_id"]:
                        raise ValidationError("Only due reminders can be snoozed")
                    r = conn.execute("SELECT * FROM reminders WHERE id = ?", (dose["reminder_id"],)).fetchone()
                    if r["kind"] != "dose":
                        raise ValidationError("This one can only be taken or skipped")
                    person = self._person_for(conn, user_id)
                    until = now + timedelta(minutes=person["snooze_minutes"])
                    conn.execute(
                        "UPDATE reminders SET status = 'snoozed', next_at = ?, updated_at = ? WHERE id = ?",
                        (iso(until), iso(now), r["id"]),
                    )
                    out.add("clear", user_id, self._tag(r["id"]))
                    out.add("event", user_id, r["id"], "snoozed", [self._dose_info(conn, dose)])
                else:
                    if dose["status"] not in ("due", "scheduled"):
                        raise ValidationError("This dose has already been answered")
                    status = "taken" if verb == "taken" else "skipped"
                    info = self._resolve(conn, dose, status, now, "app", (reason or "").strip()[:200] or None, out)
                    out.add("event", user_id, dose["reminder_id"], status, [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
            await self._flush(out)

    async def answer_from_app(self, user_id: str, rid: int, verb: str, reply: str | None,
                              taken_at: str | None = None) -> None:
        with self.db.connect() as conn:
            r = conn.execute("SELECT user_id FROM reminders WHERE id = ?", (rid,)).fetchone()
        if not r or r["user_id"] != user_id:
            raise NotFound("Reminder not found")
        at = self.taken_time(taken_at) if taken_at and verb == "TAKEN" else None
        await self.answer_reminder(rid, verb, reply, source="app", taken_at=at)

    def taken_time(self, value: str) -> datetime:
        """'8:02', '08:02:30' or a full date and time -> when it was taken. A clock time later than
        now means yesterday (taken at 11:50pm, answered after midnight). Never in the future."""
        now = self.clock()
        text = str(value).strip()
        try:
            if "T" in text or "-" in text:
                at = datetime.fromisoformat(text)
                at = at if at.tzinfo else at.replace(tzinfo=self.tz)
            else:
                parts = [int(p) for p in text.split(":")]
                if len(parts) < 2 or not (0 <= parts[0] < 24 and 0 <= parts[1] < 60):
                    raise ValueError
                local = now.astimezone(self.tz)
                at = local.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0, microsecond=0)
                if at > now + timedelta(minutes=1):
                    at -= timedelta(days=1)
        except (TypeError, ValueError):
            raise ValidationError("Taken at needs a time like 08:02") from None
        if at > now + timedelta(minutes=1):
            raise ValidationError("Taken at can't be in the future")
        if now - at > timedelta(days=1):
            raise ValidationError("Taken at must be within the last day")
        return min(at, now)
