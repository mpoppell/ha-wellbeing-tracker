"""Sending dose reminders (engine)
For: sending a due reminder, and drawing its notification with its buttons.
Remember: _render is the one place a dose notification's words and buttons are decided."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
from ..schedule import describe_time
from ..schedule import in_quiet_hours
from ..schedule import nag_params
from .basics import ACTION_PREFIX, Outbox, _hours, _join, amount_text, dose_quantity, iso, parse


class SendingPart:
    async def _send_due(self, now: datetime) -> None:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status IN ('active', 'snoozed') AND next_at IS NOT NULL "
                "AND next_at <= ? ORDER BY next_at",
                (iso(now),),
            ).fetchall()
        for r in rows:
            out = Outbox()
            with self.db.connect() as conn:
                self._send_one(conn, r["id"], now, out)
            await self._flush(out)

    def _due_doses(self, conn, rid: int) -> list:
        return conn.execute(
            "SELECT * FROM doses WHERE reminder_id = ? AND status = 'due' ORDER BY tracker_id", (rid,)
        ).fetchall()

    def _send_one(self, conn, rid: int, now: datetime, out: Outbox) -> None:
        r = conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone()
        if r["kind"] == "checkin":
            self._send_checkin(conn, r, now, out)
            return
        if r["kind"] == "hydration":
            self._send_hydration(conn, r, now, out)
            return
        if r["kind"] == "gratitude":
            self._send_good_thing(conn, r, now, out)
            return
        doses = self._due_doses(conn, rid)
        if not doses:
            self._close(conn, r, now, out)
            return
        person = self._person_for(conn, r["user_id"])
        infos = [self._dose_info(conn, d) for d in doses]
        sends = r["sends"] + 1

        if r["kind"] == "last_call":
            out.add("notify", r["user_id"], self._render(r, infos, person, sends, escalate=False, alarm=False))
            out.add("event", r["user_id"], rid, "last_call", infos)
            conn.execute(
                "UPDATE reminders SET sends = ?, status = 'active', next_at = NULL, updated_at = ? WHERE id = ?",
                (sends, iso(now), rid),
            )
            return

        schedules = [self._schedule_for(conn, d["tracker_id"]) for d in doses]
        params = [nag_params(s) for s in schedules]
        everies = [p[0] for p in params if p[0]]
        every = min(everies) if everies else None
        repeats = None if any(p[1] is None for p in params) else max(p[1] for p in params)

        hard = [s for s in schedules if s["hard_to_miss"]]
        escalate = bool(hard) and sends >= min(s["hard_after"] for s in hard)
        quiet = in_quiet_hours(person, now.astimezone(self.tz))
        alarm = escalate and any(s["alarm_sound"] for s in hard) and not quiet
        out.add("notify", r["user_id"], self._render(r, infos, person, sends, escalate=escalate, alarm=alarm))
        out.add("event", r["user_id"], rid, "sent" if sends == 1 else "repeated", infos)
        if escalate and not r["escalated"]:
            out.add("event", r["user_id"], rid, "escalated", infos)
        announced = r["announced"]
        if escalate and not announced and any(s["announce"] for s in hard) and not quiet:
            out.add("announce", r["user_id"], rid, infos)
            announced = 1

        exhausted = every is None or (repeats is not None and sends - 1 >= repeats)
        next_at = None if exhausted else iso(now + timedelta(minutes=every))
        conn.execute(
            "UPDATE reminders SET sends = ?, escalated = ?, announced = ?, status = 'active', next_at = ?, "
            "updated_at = ? WHERE id = ?",
            (sends, int(escalate or bool(r["escalated"])), announced, next_at, iso(now), rid),
        )

    def _rerender(self, conn, rid: int | None, now: datetime, out: Outbox) -> None:
        """After doses leave a reminder: close it if empty, otherwise update it quietly."""
        if not rid:
            return
        r = conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone()
        if not r or r["status"] not in ("active", "snoozed"):
            return
        doses = self._due_doses(conn, rid)
        if not doses:
            self._close(conn, r, now, out)
            return
        if r["sends"] and r["status"] == "active":
            person = self._person_for(conn, r["user_id"])
            infos = [self._dose_info(conn, d) for d in doses]
            payload = self._render(r, infos, person, r["sends"], escalate=bool(r["escalated"]), alarm=False)
            payload["data"]["alert_once"] = True
            out.add("notify", r["user_id"], payload)

    def _close(self, conn, r, now: datetime, out: Outbox) -> None:
        conn.execute(
            "UPDATE reminders SET status = 'done', next_at = NULL, updated_at = ? WHERE id = ?",
            (iso(now), r["id"]),
        )
        if r["sends"]:
            out.add("clear", r["user_id"], self._tag(r["id"]))

    @staticmethod
    def _tag(rid: int) -> str:
        return f"wbt-reminder-{rid}"

    def _dose_info(self, conn, dose) -> dict:
        t = conn.execute("SELECT name, emoji, config FROM trackers WHERE id = ?", (dose["tracker_id"],)).fetchone()
        cfg = json.loads(t["config"]) if t else {}
        quantity = dose_quantity(cfg, dose["quantity"])
        amount = amount_text(cfg, quantity)
        because = None
        if dose["anchor_entry_id"]:
            a = conn.execute(
                "SELECT t.name, e.logged_at FROM entries e JOIN trackers t ON t.id = e.tracker_id WHERE e.id = ?",
                (dose["anchor_entry_id"],),
            ).fetchone()
            if a:
                gap = parse(dose["due_at"]) - parse(a["logged_at"])
                because = f"{_hours(gap)} after your {a['name']} at {describe_time(parse(a['logged_at']).strftime('%H:%M'))}"
        return {
            "because": because,
            "dose_id": dose["id"],
            "tracker_id": dose["tracker_id"],
            "name": t["name"] if t else "Medication",
            "amount": amount,
            "quantity": quantity,
            "notes": cfg.get("notes") or "",
            "time": dose["local_time"],
            "latest": parse(dose["latest_at"]).astimezone(self.tz).strftime("%H:%M") if dose["latest_at"] else None,
        }

    def _render(self, r, infos: list[dict], person: dict, sends: int, escalate: bool, alarm: bool) -> dict:
        names = [i["name"] for i in infos]
        when = describe_time(infos[0]["time"])
        lines = []
        for i in infos:
            line = i["name"] + (f" {i['amount']}" if i["amount"] else "")
            if i["notes"]:
                line += f". {i['notes']}"
            if i.get("because") and len(infos) == 1:
                line += f"\n{i['because'][0].upper()}{i['because'][1:]}"
            lines.append(line)
        rid = r["id"]
        data = {
            "tag": self._tag(rid),
            "group": "wellbeing-tracker",
            "importance": "high",
            "priority": "high",
            "ttl": 0,
            "sticky": True,
            "persistent": not person["swipe_away"],
            "notification_icon": "mdi:pill",
            "color": "#2c5d86",
        }
        if self.panel_path:
            data["clickAction"] = self.panel_path

        if r["kind"] == "last_call":
            latest = describe_time(infos[0]["latest"]) if infos[0]["latest"] else "the latest time"
            title = f"It's past {latest} for {_join(names)}"
            message = "Skip it today, or take it anyway?"
            data["channel"] = "Medication reminders"
            data["actions"] = [
                {"action": f"{ACTION_PREFIX}TAKEN_{rid}", "title": "Taken"},
                {"action": f"{ACTION_PREFIX}SKIP_{rid}", "title": "Skip today"},
            ]
            return {"title": title, "message": message, "data": data}

        title = f"Time for {names[0]}" if len(names) == 1 else f"Time for your {when} medications"
        message = "\n".join(lines)
        if sends > 1:
            message = f"Due since {when}. " + message
        if alarm:
            data["channel"] = "alarm_stream"
        elif escalate:
            data["channel"] = "Urgent medication reminders"
        else:
            data["channel"] = "Medication reminders"
        snooze = person["snooze_minutes"]
        data["actions"] = [
            {"action": f"{ACTION_PREFIX}TAKEN_{rid}", "title": "Taken"},
            {"action": f"{ACTION_PREFIX}SNOOZE_{rid}", "title": f"Snooze {snooze} min"},
            {
                "action": f"{ACTION_PREFIX}SKIP_{rid}",
                "title": "Skip",
                "behavior": "textInput",
                "textInputButtonTitle": "Skip",
                "textInputPlaceholder": "Reason (optional)",
            },
        ]
        return {"title": title, "message": message, "data": data}
