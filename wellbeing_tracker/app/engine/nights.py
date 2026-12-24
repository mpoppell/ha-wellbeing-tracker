"""Sleep from Home Assistant (engine)
For: reading nights from Home Assistant's sleep sources, and going back to sleep.
Remember: this only reads Home Assistant; changing a night is in sleep_view.py."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
from .. import sleep as sleepdata
from ..schedule import schedule_settings
from .basics import ESTIMATES, RANK_SQL, iso, log, parse


class NightsPart:
    async def sync_nights(self, days: int = 3, user_id: str | None = None) -> int:
        """Save recent nights from Home Assistant, and fill in Sleep hours. Returns nights saved."""
        if not hasattr(self.ha, "get_history"):
            return 0
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM trackers WHERE kind = 'sleep'").fetchall()
        trackers = [{**dict(r), "config": json.loads(r["config"] or "{}")} for r in rows]
        trackers = [t for t in trackers if (t["config"].get("nights") or self.wake_source(t["user_id"]))
                    and (user_id is None or t["user_id"] == user_id)]
        now = self.clock()
        start = iso(now - timedelta(days=days + 1))  # estimates need the evening before
        saved = 0
        for t in trackers:
            src = t["config"].get("nights") or {}
            hist = lambda entity, attrs=False: self.ha.get_history(entity, start, iso(now), attributes=attrs)  # noqa: E731
            nights = []
            if src.get("tracking"):
                tracking = await hist(src["tracking"], True)
                phases = await hist(src["phases"], True) if src.get("phases") else []
                # Sleep as Android's own record of each night (its stages, as the app worked them
                # out), from Life Dashboard: replaces the estimate from live phases once it arrives.
                records = await self._sleep_records(t, src, now - timedelta(days=days + 1))
                nights += sleepdata.nights_from_sleep_as_android(tracking, phases, self.tz, records=records)
            # Home Assistant's Awake switch, for nights Sleep as Android didn't track (see SLEEP_PRIORITY).
            switch = self.wake_source(t["user_id"])
            if switch:
                nights += sleepdata.nights_from_awake_switch(await hist(switch, True), self.tz, now)
            segments = sleepdata.nights_from_segments(await hist(src["segments"], True)) if src.get("segments") else []
            nights += segments
            if src.get("lights") or src.get("charging") or src.get("in_use"):
                signals = {
                    "lights": [await hist(x) for x in src.get("lights") or []],
                    "charging": await hist(src["charging"]) if src.get("charging") else None,
                    "in_use": await hist(src["in_use"]) if src.get("in_use") else None,
                }
                confidence = await hist(src["confidence"]) if src.get("confidence") else None
                nights += sleepdata.nights_from_home(signals, self.tz, now, days, segments=segments, confidence=confidence)
            mornings = set()
            with self.db.connect() as conn:
                for n in nights:
                    info = sleepdata.summary(n, self.tz)
                    phases_json = json.dumps([[iso(s), iso(e), p] for s, e, p in n["phases"]])
                    why = json.dumps(n.get("why") or [])
                    if n["source"] in ESTIMATES:
                        # an estimate for a morning is replaced, not added to, when the data changes
                        conn.execute("DELETE FROM sleep_nights WHERE tracker_id = ? AND night = ? AND source = ? AND start_at != ?",
                                     (t["id"], info["night"], n["source"], iso(n["start"])))
                    elif n["source"] == "sleep_as_android":
                        # a corrected Sleep as Android night (an earlier start found) replaces the old
                        # version of the same night rather than sitting beside it
                        conn.execute("DELETE FROM sleep_nights WHERE tracker_id = ? AND source = 'sleep_as_android' "
                                     "AND start_at != ? AND start_at < ? AND end_at > ?",
                                     (t["id"], iso(n["start"]), iso(n["end"]), iso(n["start"])))
                    cur = conn.execute(
                        "INSERT INTO sleep_nights (user_id, tracker_id, night, start_at, end_at, phases, source, updated_at, why) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(tracker_id, start_at) DO UPDATE SET "
                        "end_at = excluded.end_at, phases = excluded.phases, night = excluded.night, source = excluded.source, "
                        "updated_at = excluded.updated_at, why = excluded.why "
                        "WHERE sleep_nights.source NOT IN ('you', 'removed') "
                        # the same start from a less trusted source (the Awake switch going to sleep
                        # when Sleep as Android starts) doesn't replace a better one
                        f"AND {RANK_SQL.format('excluded')} <= {RANK_SQL.format('sleep_nights')} "
                        "AND (sleep_nights.phases != excluded.phases "
                        "OR sleep_nights.end_at != excluded.end_at OR IFNULL(sleep_nights.why, '') != excluded.why)",
                        (t["user_id"], t["id"], info["night"], iso(n["start"]), iso(n["end"]), phases_json, n["source"], iso(now), why))
                    saved += cur.rowcount
                    mornings.add(info["night"])
                for night in mornings:
                    self._sleep_hours(conn, t, night)
        return saved

    async def _sleep_records(self, t: dict, src: dict, since: datetime) -> list[dict]:
        """Sleep as Android's own records of recent nights: the one Life Dashboard's Last sleep
        asleep sensor shows now (chosen, or found when nothing is), kept with those seen before.
        Its phases are only in the current state, never in history, so each is saved as it's seen."""
        states = await self.ha.get_states() if hasattr(self.ha, "get_states") else []
        entity = src.get("record") or next(
            (i for i in sorted(x.get("entity_id", "") for x in states or [])
             if i.startswith("sensor.") and i.endswith("_last_sleep_asleep")), None)
        current = next((x for x in states or [] if x.get("entity_id") == entity), None) if entity else None
        stamp = iso(self.clock())
        with self.db.connect() as conn:
            for rec in sleepdata.records_from_life_dashboard([current] if current else []):
                conn.execute(
                    "INSERT INTO sleep_records (tracker_id, start_at, end_at, phases, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(tracker_id, start_at) DO UPDATE SET end_at = excluded.end_at, phases = excluded.phases, "
                    "updated_at = excluded.updated_at WHERE sleep_records.phases != excluded.phases "
                    "OR sleep_records.end_at != excluded.end_at",
                    (t["id"], iso(rec["start"]), iso(rec["end"]),
                     json.dumps([[iso(a), iso(b), ph] for a, b, ph in rec["phases"]]), stamp))
            rows = conn.execute("SELECT * FROM sleep_records WHERE tracker_id = ? AND end_at > ? ORDER BY start_at",
                                (t["id"], iso(since))).fetchall()
        return [{"start": parse(r["start_at"]), "end": parse(r["end_at"]), "record": True,
                 "phases": [(parse(a), parse(b), ph) for a, b, ph in json.loads(r["phases"])]} for r in rows]

    def back_to_sleep(self, user_id: str, at: datetime) -> dict:
        """Back to sleep after getting up this morning (Home Assistant restarted sleep tracking).
        The wake-up doesn't count after all: the next one does. Medications due "when I wake up"
        that haven't been sent yet wait for it; any already sent stay as they are."""
        day = at.astimezone(self.tz).date().isoformat()
        with self.db.connect() as conn:
            row = conn.execute("SELECT woke_at FROM wake_days WHERE user_id = ? AND day = ?", (user_id, day)).fetchone()
            if row and parse(row["woke_at"]) <= at:
                conn.execute("DELETE FROM wake_days WHERE user_id = ? AND day = ?", (user_id, day))
                wake_meds = [r["tracker_id"] for r in conn.execute(
                    "SELECT tracker_id, settings FROM schedules WHERE user_id = ?", (user_id,)).fetchall()
                    if schedule_settings(json.loads(r["settings"]))["mode"] == "wake"]
                if wake_meds:
                    marks = ",".join("?" * len(wake_meds))
                    conn.execute(f"DELETE FROM doses WHERE local_day = ? AND status = 'scheduled' AND tracker_id IN ({marks})",
                                 (day, *wake_meds))
                log.info("%s went back to sleep (%s): waiting for the next wake-up",
                         user_id, at.astimezone(self.tz).strftime("%H:%M"))
        return self.wake_status(user_id)
