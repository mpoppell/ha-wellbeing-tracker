"""Your nights (engine)
For: the nights the screen shows, and changing, trimming or removing one.
Remember: a trim hides part of a night; untrim brings it back."""

from __future__ import annotations

from datetime import date
from datetime import datetime
from datetime import timedelta
import json
from .. import sleep as sleepdata
from ..trackers import ValidationError
from .basics import ESTIMATES, iso, parse


class SleepViewPart:
    def _nights(self, conn, tracker_id: int, since: str | None = None, night: str | None = None) -> dict[str, dict]:
        """{morning: the night that counts}, removed mornings included (source "removed")."""
        sql, args = "SELECT * FROM sleep_nights WHERE tracker_id = ?", [tracker_id]
        if since:
            sql += " AND night > ?"
            args.append(since)
        if night:
            sql += " AND night = ?"
            args.append(night)
        best: dict[str, dict] = {}
        raw: dict[str, dict] = {}
        for r in conn.execute(sql, args).fetchall():
            n = {"start": parse(r["start_at"]), "end": parse(r["end_at"]), "source": r["source"],
                 "phases": [(parse(s), parse(e), p) for s, e, p in json.loads(r["phases"])],
                 "why": json.loads(r["why"]) if r["why"] else []}
            info = sleepdata.summary(n, self.tz)
            info["night"] = r["night"]
            info["estimate"] = r["source"] in ESTIMATES
            rank = (self.SLEEP_PRIORITY.get(r["source"], 9), -info["in_bed"])
            if r["night"] not in best or rank < best[r["night"]]["_rank"]:
                best[r["night"]] = {**info, "_rank": rank}
                raw[r["night"]] = n
        # Your trims: only the time you chose counts, with the night's phases kept as they are.
        trims = {r["night"]: r for r in conn.execute("SELECT * FROM sleep_trims WHERE tracker_id = ?", (tracker_id,))}
        local = lambda d: d.astimezone(self.tz).isoformat(timespec="minutes")  # noqa: E731
        for day, t in trims.items():
            n = raw.get(day)
            if not n or n["source"] in ("you", "removed"):
                continue
            cut = sleepdata.trim(n, parse(t["start_at"]), parse(t["end_at"]))
            if cut["end"] <= cut["start"]:
                continue
            cut["why"] = list(n["why"]) + [{"at": local(cut["start"]), "what": f"Trimmed by you: counted from "
                                            f"{cut['start'].astimezone(self.tz).strftime('%H:%M')} to {cut['end'].astimezone(self.tz).strftime('%H:%M')}"}]
            info = sleepdata.summary(cut, self.tz)
            info["night"] = day
            info["estimate"] = best[day]["estimate"]
            info["trimmed"] = {"tracked_start": local(n["start"]), "tracked_end": local(n["end"]),
                               "tracked_phases": sleepdata.summary(n, self.tz)["phases"]}
            best[day] = {**info, "_rank": best[day]["_rank"]}
        return best

    def _sleep_hours(self, conn, t: dict, night: str) -> None:
        """Sleep hours for a morning, from the night that counts. Anything you entered yourself wins."""
        n = self._nights(conn, t["id"], night=night).get(night)
        if not n:
            return
        if n["source"] == "removed":
            conn.execute("DELETE FROM entries WHERE tracker_id = ? AND day = ? AND source = 'ha'", (t["id"], night))
            return
        self._write_from_ha(conn, t, date.fromisoformat(night), n["asleep"] / 60, parse(n["end"]))

    def sleep_view(self, user_id: str, days: int = 14) -> dict:
        """Recent nights, newest first, for the sleep screen."""
        tracker = next((t for t in self.db.list_trackers(user_id, include_hidden=True) if t["kind"] == "sleep"), None)
        if not tracker:
            return {"tracker_id": None, "configured": False, "nights": []}
        cfg = tracker["config"]
        since = (self._local_today(self.clock()) - timedelta(days=days)).isoformat()
        with self.db.connect() as conn:
            best = self._nights(conn, tracker["id"], since=since)
        nights = [{k: v for k, v in n.items() if k != "_rank"} for n in best.values() if n["source"] != "removed"]
        return {"tracker_id": tracker["id"], "configured": bool(cfg.get("nights") or self.wake_source(user_id)),
                "source": cfg.get("nights"), "awake_switch": self.wake_source(user_id),
                "goal": cfg.get("goal") or 8, "nights": sorted(nights, key=lambda n: n["night"], reverse=True)}

    def _sleep_tracker(self, user_id: str) -> dict:
        tracker = next((t for t in self.db.list_trackers(user_id, include_hidden=True) if t["kind"] == "sleep"), None)
        if not tracker:
            raise ValidationError("Add a Sleep item first")
        return {**tracker, "user_id": user_id}

    def set_night(self, user_id: str, night: str, start: str, end: str,
                  bed: str | None = None, up: str | None = None) -> dict:
        """Your own times for a night: when you fell asleep and woke up, and optionally when you
        went to bed and got up (time in bed). Fills in that morning's Sleep hours, keeping any
        sleep quality you've given."""
        tracker = self._sleep_tracker(user_id)
        try:
            day = date.fromisoformat(night)
            s, e = parse(start), parse(end)
            b = parse(bed) if bed else s
            u = parse(up) if up else e
        except (TypeError, ValueError):
            raise ValidationError("Choose when you fell asleep and woke up") from None
        if not timedelta(minutes=30) <= e - s <= timedelta(hours=16):
            raise ValidationError("Time asleep must be between 30 minutes and 16 hours")
        if b > s:
            raise ValidationError("You went to bed after you fell asleep? Check the times")
        if u < e:
            raise ValidationError("You got up before you woke up? Check the times")
        if u - b > timedelta(hours=20):
            raise ValidationError("Time in bed must be 20 hours or less")
        if e.astimezone(self.tz).date() != day:
            raise ValidationError("Wake up on the morning of that day")
        phases = ([[iso(b), iso(s), "awake"]] if s > b else []) + [[iso(s), iso(e), sleepdata.ASLEEP]] \
            + ([[iso(e), iso(u), "awake"]] if u > e else [])
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sleep_nights WHERE tracker_id = ? AND night = ? AND source IN ('you', 'removed')",
                         (tracker["id"], night))
            conn.execute(
                "INSERT INTO sleep_nights (user_id, tracker_id, night, start_at, end_at, phases, source, updated_at, why) "
                "VALUES (?, ?, ?, ?, ?, ?, 'you', ?, '[]') ON CONFLICT(tracker_id, start_at) DO UPDATE SET "
                "end_at = excluded.end_at, phases = excluded.phases, source = 'you', night = excluded.night, updated_at = excluded.updated_at",
                (user_id, tracker["id"], night, iso(b), iso(u), json.dumps(phases), iso(self.clock())))
            self._your_sleep_hours(conn, tracker, night, (e - s).total_seconds() / 3600, e)
        return self.sleep_view(user_id, 30)

    def _your_sleep_hours(self, conn, tracker: dict, night: str, hours: float, at: datetime) -> None:
        """You set the times, so Sleep hours follow them, whoever wrote them before. Quality is kept."""
        row = conn.execute("SELECT id, value_json FROM entries WHERE tracker_id = ? AND day = ?", (tracker["id"], night)).fetchone()
        stamp = iso(self.clock())
        if row:
            v = json.loads(row["value_json"] or "{}")
            v["hours"] = round(hours, 2)
            v.setdefault("quality", None)
            conn.execute("UPDATE entries SET value_num = ?, value_json = ?, updated_at = ? WHERE id = ?",
                         (round(hours, 2), json.dumps(v), stamp, row["id"]))
        else:
            conn.execute(
                "INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, value_json, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'app', ?, ?)",
                (tracker["user_id"], tracker["id"], night, at.astimezone(self.tz).isoformat(timespec="seconds"),
                 round(hours, 2), json.dumps({"hours": round(hours, 2), "quality": None}), stamp, stamp))

    def remove_night(self, user_id: str, night: str) -> dict:
        """Not a night's sleep (you were away, or it's wrong): leave the morning empty."""
        tracker = self._sleep_tracker(user_id)
        day = date.fromisoformat(night)
        noon = datetime.combine(day, datetime.min.time(), self.tz).replace(hour=12)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sleep_nights WHERE tracker_id = ? AND night = ? AND source IN ('you', 'removed')",
                         (tracker["id"], night))
            conn.execute(
                "INSERT INTO sleep_nights (user_id, tracker_id, night, start_at, end_at, phases, source, updated_at, why) "
                "VALUES (?, ?, ?, ?, ?, '[]', 'removed', ?, '[]')",
                (user_id, tracker["id"], night, iso(noon), iso(noon), iso(self.clock())))
            self._sleep_hours(conn, tracker, night)
        return self.sleep_view(user_id, 30)

    def reset_night(self, user_id: str, night: str) -> dict:
        """Undo your changes to a night and go back to what Home Assistant says."""
        tracker = self._sleep_tracker(user_id)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sleep_nights WHERE tracker_id = ? AND night = ? AND source IN ('you', 'removed')",
                         (tracker["id"], night))
            conn.execute("DELETE FROM sleep_trims WHERE tracker_id = ? AND night = ?", (tracker["id"], night))
            self._sleep_hours(conn, tracker, night)
        return self.sleep_view(user_id, 30)

    def trim_night(self, user_id: str, night: str, start: str, end: str) -> dict:
        """Count only part of a tracked night, from start to end: the bit before you fell asleep, or
        after you got up, left out. The night's phases stay as they were recorded."""
        tracker = self._sleep_tracker(user_id)
        try:
            date.fromisoformat(night)
            s, e = parse(start), parse(end)
        except (TypeError, ValueError):
            raise ValidationError("Choose when counting starts and stops") from None
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sleep_trims WHERE tracker_id = ? AND night = ?", (tracker["id"], night))
            n = self._nights(conn, tracker["id"], night=night).get(night)
            if not n or n["source"] in ("you", "removed"):
                raise ValidationError("There's no tracked night to trim. Use Change times instead")
            first, last = parse(n["start"]), parse(n["end"])
            if s >= e:
                raise ValidationError("Counting has to start before it stops")
            slack = timedelta(minutes=1)  # the times shown are rounded to the minute
            if s < first - slack or e > last + slack:
                raise ValidationError(f"Trimming can only shorten the night: choose times between "
                                      f"{first.astimezone(self.tz).strftime('%H:%M')} and {last.astimezone(self.tz).strftime('%H:%M')}")
            s, e = max(s, first), min(e, last)
            if e - s < timedelta(minutes=30):
                raise ValidationError("Leave at least 30 minutes")
            if s > first or e < last:
                conn.execute("INSERT INTO sleep_trims (tracker_id, night, start_at, end_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                             (tracker["id"], night, iso(s), iso(e), iso(self.clock())))
            self._sleep_hours(conn, tracker, night)
        return self.sleep_view(user_id, 30)

    def untrim_night(self, user_id: str, night: str) -> dict:
        """Count the whole tracked night again."""
        tracker = self._sleep_tracker(user_id)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sleep_trims WHERE tracker_id = ? AND night = ?", (tracker["id"], night))
            self._sleep_hours(conn, tracker, night)
        return self.sleep_view(user_id, 30)
