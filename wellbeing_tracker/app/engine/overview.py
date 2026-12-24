"""Overview and Home Assistant readings (engine)
For: what Home Assistant's entities show for a person, and readings written in from Home Assistant.
Remember: person_overview is what the integration's entities show; every account in Home Assistant can see it."""

from __future__ import annotations

from datetime import datetime
from datetime import time
from datetime import timedelta
import json
from .basics import day_values, iso


class OverviewPart:
    def person_overview(self, user: dict) -> dict:
        """Everything the dashboard card and Home Assistant entities show for one person."""
        uid = user["id"]
        now = self.clock()
        today = self._local_today(now)
        doses = [d for d in self.doses_today(uid) if d["local_day"] == today.isoformat()]
        upcoming = sorted((d for d in doses if d["status"] in ("scheduled", "due")), key=lambda d: d["time"])
        next_dose = None
        if upcoming:
            d = upcoming[0]
            h, m = map(int, d["time"].split(":"))
            next_dose = {"at": datetime.combine(today, time(h, m), self.tz).isoformat(), "name": d["name"],
                         "amount": d["amount"], "status": d["status"]}
        trackers = {t["id"]: t for t in self.db.list_trackers(uid, include_hidden=True)}
        supply = []
        for s in self.supply_overview(uid):
            t = trackers.get(s["tracker_id"])
            if t:
                supply.append({"tracker_id": t["id"], "name": t["name"], **s["status"]})
        due_scripts = sorted((s for s in supply if s.get("script_by")), key=lambda s: s["script_by"])
        mood = None
        mood_t = next((t for t in trackers.values() if t.get("key") == "mood" and t["kind"] == "rating"), None)
        if mood_t:
            entries = self.db.list_entries(uid, today.isoformat(), today.isoformat())
            e = next((x for x in entries if x["tracker_id"] == mood_t["id"]), None)
            if e:
                labels = mood_t["config"].get("labels") or []
                v = int(e["value_num"])
                label = labels[v - mood_t["config"]["min"]] if labels else None
                mood = {"value": v, "max": mood_t["config"]["max"], "label": label, "at": e["logged_at"]}
        return {
            "user_id": uid,
            "name": user["display_name"] or user["username"] or "Someone",
            "delivery": self.delivery_status(uid),
            "inbox": self.inbox(uid),
            "doses": [{k: d[k] for k in ("dose_id", "tracker_id", "name", "amount", "quantity", "time", "status")} for d in doses],
            "next_dose": next_dose,
            "supply": supply,
            "doctor": {"by": due_scripts[0]["script_by"], "by_text": due_scripts[0]["script_by_text"],
                       "names": [s["name"] for s in due_scripts if s["script_by"] == due_scripts[0]["script_by"]]}
            if due_scripts else None,
            "medications": [{"id": t["id"], "name": t["name"], "emoji": t.get("emoji"),
                             "usual": t["config"].get("quantity") or 1}
                            for t in trackers.values() if t["kind"] == "medication" and not t["hidden"]],
            "mood": mood,
            "mood_scale": {"tracker_id": mood_t["id"], "min": mood_t["config"]["min"], "max": mood_t["config"]["max"],
                           "labels": mood_t["config"].get("labels") or []} if mood_t else None,
            "wake": self.wake_status(uid),
            "water": self.water_status(uid),
        }

    async def sync_sources(self, days: int = 2, user_id: str | None = None, tracker_id: int | None = None) -> int:
        """Fill in linked items from Home Assistant's history for the last few days. Returns days written."""
        if not hasattr(self.ha, "get_history"):
            return 0
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM trackers WHERE kind IN ('factor', 'sleep')").fetchall()
        linked = []
        for r in rows:
            cfg = json.loads(r["config"] or "{}")
            if r["kind"] == "sleep" and cfg.get("nights"):
                continue  # nights from Sleep as Android fill in Sleep instead
            if cfg.get("source") and (user_id is None or r["user_id"] == user_id) and (tracker_id is None or r["id"] == tracker_id):
                linked.append({**dict(r), "config": cfg})
        if not linked:
            return 0
        units = {s.get("entity_id"): (s.get("attributes") or {}).get("unit_of_measurement")
                 for s in await self.ha.get_states()}
        now = self.clock()
        today = self._local_today(now)
        first = today - timedelta(days=days - 1)
        start = datetime.combine(first, time(0, 0), self.tz)
        written = 0
        for t in linked:
            src = t["config"]["source"]
            points = await self.ha.get_history(src["entity_id"], iso(start), iso(now))
            values = day_values(points, src["value"], self.tz, start)
            scale = 1.0
            if t["kind"] == "sleep":
                scale = {"min": 1 / 60, "s": 1 / 3600, "ms": 1 / 3600000, "d": 24}.get(units.get(src["entity_id"]) or "h", 1.0)
            with self.db.connect() as conn:
                for day, (value, at) in values.items():
                    if self._write_from_ha(conn, t, day, value * scale, at):
                        written += 1
        return written

    def _write_from_ha(self, conn, t: dict, day, value: float, at: datetime) -> bool:
        """One day's value. Anything you entered yourself that day is left alone."""
        rows = conn.execute("SELECT id, source, value_num, value_json FROM entries WHERE tracker_id = ? AND day = ?",
                            (t["id"], day.isoformat())).fetchall()
        if any(r["source"] != "ha" for r in rows):
            return False
        if t["kind"] == "sleep":
            if not 0 <= value <= 24:
                return False
            num, js = None, json.dumps({"hours": round(value, 2), "quality": None})
        else:
            if value < 0:
                return False
            num = int(round(value)) if t["config"].get("mode") == "count" else round(value, 2)
            js = None
        logged = at.astimezone(self.tz).isoformat(timespec="seconds")
        stamp = iso(self.clock())
        if rows:
            r = rows[0]
            if r["value_num"] == num and r["value_json"] == js:
                return False
            conn.execute("UPDATE entries SET value_num = ?, value_json = ?, logged_at = ?, updated_at = ? WHERE id = ?",
                         (num, js, logged, stamp, r["id"]))
        else:
            conn.execute(
                "INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, value_json, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'ha', ?, ?)",
                (t["user_id"], t["id"], day.isoformat(), logged, num, js, stamp, stamp))
        return True
