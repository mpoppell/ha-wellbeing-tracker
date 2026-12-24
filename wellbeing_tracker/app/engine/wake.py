"""Waking up (engine)
For: working out when you're up, from your phone, sensors or the Awake switch, for reminders that wait until you're up.
Remember: wake_source is the sensor you chose to say you're up; the Awake switch can say so too."""

from __future__ import annotations

from datetime import datetime
from datetime import time
from datetime import timedelta
import json
from ..schedule import first_unplug
from ..schedule import number_for_day
from ..schedule import runs_on
from ..schedule import schedule_settings
from .basics import CONDITIONS_EVERY, guess_charger, iso, log, parse


class WakePart:
    def _wake_settings(self, conn, user_id: str) -> dict:
        """The person's wake-up settings, with the charging sensor Sleep uses as the default."""
        w = dict(self._person_for(conn, user_id)["wake"])
        if not w["entity"]:
            for r in conn.execute("SELECT config FROM trackers WHERE user_id = ? AND kind = 'sleep'", (user_id,)):
                charging = (json.loads(r["config"] or "{}").get("nights") or {}).get("charging")
                if charging:
                    w["entity"] = charging
                    break
        return w

    async def _read_conditions(self, now: datetime) -> None:
        """At most once a minute: read the sensors that wake-up and "only on days when" schedules
        need, and notice anyone who has just got up."""
        if self._conditions_at and now - self._conditions_at < CONDITIONS_EVERY:
            return
        self._conditions_at = now
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT s.user_id, s.settings FROM schedules s JOIN trackers t ON t.id = s.tracker_id "
                "WHERE s.enabled = 1 AND t.hidden = 0").fetchall()
            scheds = [(r["user_id"], schedule_settings(json.loads(r["settings"]))) for r in rows]
            wake = {u: self._wake_settings(conn, u) for u, s in scheds if s["mode"] == "wake"}
            devices = {u: self._person_for(conn, u)["devices"] for u, w in wake.items() if not w["entity"]}
        wanted = {w["entity"] for w in wake.values() if w["entity"]}
        for _, s in scheds:
            ow = s.get("only_when") or {}
            if ow.get("entity_id"):
                wanted.add(ow["entity_id"])
                if isinstance(ow.get("at_least"), str):
                    wanted.add(ow["at_least"])
        if not wanted and not devices:
            self._ha_states = {}
            return
        states = await self.ha.get_states()
        for user_id, devs in devices.items():
            guess = guess_charger(devs, states or [])
            if guess:
                self._wake_guess[user_id] = guess
                wake[user_id]["entity"] = guess
                wanted.add(guess)
            else:
                self._wake_guess.pop(user_id, None)
        self._ha_states = {x.get("entity_id"): x for x in states or [] if x.get("entity_id") in wanted}
        for user_id, w in wake.items():
            await self._detect_wake(user_id, w, now)

    async def _detect_wake(self, user_id: str, w: dict, now: datetime) -> None:
        today = self._local_today(now)
        h, m = map(int, w["earliest"].split(":"))
        earliest = datetime.combine(today, time(h, m), self.tz)
        if now < earliest:
            return
        if self.wake_source(user_id):
            return  # Home Assistant's Awake switch says when (see /api/integration/wake)
        if not w["entity"]:
            if (user_id, today.isoformat()) not in self._wake_warned:
                self._wake_warned.add((user_id, today.isoformat()))
                log.warning("Can't tell when %s gets up: no phone charging sensor is set (Settings, "
                            "When I wake up) and none was found for their phone", user_id)
            return
        with self.db.connect() as conn:
            if conn.execute("SELECT 1 FROM wake_days WHERE user_id = ? AND day = ?", (user_id, today.isoformat())).fetchone():
                return
        st = self._ha_states.get(w["entity"])
        if not st:
            if (user_id, today.isoformat()) not in self._wake_warned:
                self._wake_warned.add((user_id, today.isoformat()))
                log.warning("Can't tell when %s gets up: %s isn't in Home Assistant", user_id, w["entity"])
            return
        changed = f"{today}|{st.get('last_changed')}"
        if self._wake_seen.get(user_id) == changed:
            return  # nothing new since we last looked
        if not hasattr(self.ha, "get_history"):
            return
        hist = await self.ha.get_history(w["entity"], iso(earliest - timedelta(hours=20)), iso(now))
        if hist:
            self._wake_seen[user_id] = changed  # only skip next time if this look actually worked
        else:
            log.warning("Couldn't read the history of %s to see when %s got up", w["entity"], user_id)
        woke = first_unplug(hist, earliest, w["min_hours"])
        if woke:
            self.mark_awake(user_id, woke, "charger")
        elif st.get("state") == "off":
            log.info("%s came off charge but it doesn't count as getting up (before %s, or charged "
                     "under %s hours)", w["entity"], w["earliest"], w["min_hours"])

    def wake_source(self, user_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT entity_id FROM wake_sources WHERE user_id = ?", (user_id,)).fetchone()
        return row["entity_id"] if row else None

    def set_wake_source(self, user_id: str, entity_id: str | None) -> None:
        with self.db.connect() as conn:
            if entity_id:
                conn.execute("INSERT INTO wake_sources (user_id, entity_id, updated_at) VALUES (?, ?, ?) "
                             "ON CONFLICT(user_id) DO UPDATE SET entity_id = excluded.entity_id, "
                             "updated_at = excluded.updated_at", (user_id, entity_id, iso(self.clock())))
            else:
                conn.execute("DELETE FROM wake_sources WHERE user_id = ?", (user_id,))

    def mark_awake(self, user_id: str, at: datetime, source: str = "you") -> dict:
        """Record when someone got up today. The first one counts; later ones change nothing."""
        day = at.astimezone(self.tz).date().isoformat()
        with self.db.connect() as conn:
            cur = conn.execute("INSERT OR IGNORE INTO wake_days (user_id, day, woke_at, source) VALUES (?, ?, ?, ?)",
                               (user_id, day, iso(at), source))
        if cur.rowcount:
            log.info("%s is up (%s, %s)", user_id, at.astimezone(self.tz).strftime("%H:%M"), source)
        return self.wake_status(user_id)

    def _condition_met(self, s: dict, day) -> bool:
        ow = s.get("only_when")
        if not ow:
            return True
        value = number_for_day(self._ha_states.get(ow["entity_id"]), day)
        limit = ow["at_least"]
        if isinstance(limit, str):
            limit = number_for_day(self._ha_states.get(limit), day)
        return value is not None and limit is not None and value >= limit

    def _generate_wake(self, conn, row, s: dict, now: datetime) -> None:
        """One dose a day, due when you get up (or at the fallback time if no wake-up is seen)."""
        tid = row["tracker_id"]
        today = self._local_today(now)
        if not runs_on(s, today):
            return
        if conn.execute("SELECT 1 FROM doses WHERE tracker_id = ? AND local_day = ? AND status != 'cancelled'",
                        (tid, today.isoformat())).fetchone():
            return
        woke = conn.execute("SELECT woke_at FROM wake_days WHERE user_id = ? AND day = ?",
                            (row["user_id"], today.isoformat())).fetchone()
        w = self._wake_settings(conn, row["user_id"])
        if woke:
            due = parse(woke["woke_at"]) + timedelta(minutes=s["wake_after"])
        elif w["fallback"]:
            h, m = map(int, w["fallback"].split(":"))
            due = datetime.combine(today, time(h, m), self.tz)
            if now < due:
                return
        else:
            return
        if iso(due) < row["active_from"]:
            return  # set up after today's wake-up (or fallback): starts tomorrow
        if not self._condition_met(s, today):
            return
        latest = None
        if s["latest_time"]:
            h, m = map(int, s["latest_time"].split(":"))
            latest = datetime.combine(today, time(h, m), self.tz)
            if due >= latest:
                return
        local = due.astimezone(self.tz)
        conn.execute(
            """
            INSERT OR IGNORE INTO doses (user_id, tracker_id, due_at, local_day, local_time, latest_at, status)
            VALUES (?, ?, ?, ?, ?, ?, 'scheduled')
            """,
            (row["user_id"], tid, iso(due), today.isoformat(), local.strftime("%H:%M"), iso(latest) if latest else None),
        )

    def wake_status(self, user_id: str) -> dict:
        """Whether you're up today, and which medications are waiting for it."""
        now = self.clock()
        today = self._local_today(now)
        with self.db.connect() as conn:
            woke = conn.execute("SELECT woke_at, source FROM wake_days WHERE user_id = ? AND day = ?",
                                (user_id, today.isoformat())).fetchone()
            w = self._wake_settings(conn, user_id)
            rows = conn.execute(
                "SELECT s.tracker_id, s.settings, t.name FROM schedules s JOIN trackers t ON t.id = s.tracker_id "
                "WHERE s.user_id = ? AND s.enabled = 1 AND t.hidden = 0 ORDER BY t.sort_order, t.name", (user_id,)).fetchall()
            waiting = []
            for r in rows:
                s = schedule_settings(json.loads(r["settings"]))
                if s["mode"] != "wake" or not runs_on(s, today):
                    continue
                if conn.execute("SELECT 1 FROM doses WHERE tracker_id = ? AND local_day = ? AND status != 'cancelled'",
                                (r["tracker_id"], today.isoformat())).fetchone():
                    continue
                if s.get("only_when") and not self._condition_met(s, today):
                    continue
                waiting.append({"tracker_id": r["tracker_id"], "name": r["name"], "conditional": bool(s.get("only_when"))})
        return {
            "woke_at": parse(woke["woke_at"]).astimezone(self.tz).strftime("%H:%M") if woke else None,
            "at": woke["woke_at"] if woke else None,
            "source": woke["source"] if woke else None,
            "waiting": [] if woke else waiting,
            "fallback": w["fallback"],
            "entity": w["entity"] or self._wake_guess.get(user_id),
            "managed_by": self.wake_source(user_id),
        }
