"""People and schedules (engine)
For: each person's settings and medication schedules, and which person and schedule a reminder belongs to.
Remember: saving a schedule cancels its reminders that are now wrong."""

from __future__ import annotations

from datetime import datetime
import json
from ..schedule import normalise_person_settings
from ..schedule import normalise_schedule
from ..schedule import person_settings
from ..schedule import schedule_settings
from ..trackers import ValidationError
from .basics import Outbox, iso


class PeoplePart:
    def get_person(self, user_id: str) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT settings FROM person_settings WHERE user_id = ?", (user_id,)).fetchone()
        return person_settings(json.loads(row["settings"]) if row else None)

    def save_person(self, user_id: str, data: dict) -> dict:
        """Save person settings. Anything not included keeps its current value."""
        current = self.get_person(user_id)
        merged = {**current, **data}
        for group in ("checkins", "hydration", "dashboard", "wake"):
            if isinstance(data.get(group), dict):
                merged[group] = {**current[group], **data[group]}
        clean = normalise_person_settings(merged)
        for g in clean["med_groups"]:
            for it in g["items"]:
                t = self.db.get_tracker(user_id, it["tracker_id"])  # NotFound if not theirs
                if t["kind"] != "medication":
                    raise ValidationError(f"{g['name']}: only medications can be in a group")
        clean["checkins_from"] = current.get("checkins_from")
        if clean["checkins"] != current["checkins"] or (clean["checkins"]["enabled"] and not clean["checkins_from"]):
            clean["checkins_from"] = iso(self.clock())
            with self.db.connect() as conn:
                conn.execute("DELETE FROM checkins WHERE user_id = ? AND status = 'scheduled'", (user_id,))
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO person_settings (user_id, settings) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET settings = excluded.settings",
                (user_id, json.dumps(clean)),
            )
        return clean

    def get_schedule(self, user_id: str, tracker_id: int) -> dict:
        tracker = self.db.get_tracker(user_id, tracker_id)
        if tracker["kind"] != "medication":
            raise ValidationError("Reminders are for medications")
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE tracker_id = ?", (tracker_id,)).fetchone()
        if not row:
            return {"enabled": False, "settings": schedule_settings(None)}
        return {"enabled": bool(row["enabled"]), "settings": schedule_settings(json.loads(row["settings"]))}

    async def save_schedule(self, user_id: str, tracker_id: int, enabled: bool, data: dict) -> dict:
        tracker = self.db.get_tracker(user_id, tracker_id)
        if tracker["kind"] != "medication":
            raise ValidationError("Reminders are for medications")
        clean = normalise_schedule(data)
        usual = tracker["config"].get("quantity") or 1
        # Only keep amounts that differ from the usual number, so changing the usual number later
        # changes every time that wasn't set on purpose.
        clean["amounts"] = {k: v for k, v in clean["amounts"].items() if v != usual}
        for rule in clean["after"]:
            target = self.db.get_tracker(user_id, rule["tracker_id"])  # NotFound if not theirs
            if target["kind"] != "medication":
                raise ValidationError("Reminders can only be timed from a medication")
        now = self.clock()
        out = Outbox()
        async with self.lock:
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO schedules (tracker_id, user_id, enabled, settings, active_from, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tracker_id) DO UPDATE SET
                        enabled = excluded.enabled, settings = excluded.settings,
                        active_from = excluded.active_from, updated_at = excluded.updated_at
                    """,
                    (tracker_id, user_id, int(bool(enabled)), json.dumps(clean), iso(now), iso(now)),
                )
                # Future doses follow the new settings; anything already due stays.
                conn.execute("DELETE FROM doses WHERE tracker_id = ? AND status = 'scheduled'", (tracker_id,))
                if not enabled:
                    rids = self._cancel_due(conn, tracker_id, now)
                    for rid in rids:
                        self._rerender(conn, rid, now, out)
            await self._flush(out)
        await self.tick()
        return self.get_schedule(user_id, tracker_id)

    def _cancel_due(self, conn, tracker_id: int, now: datetime) -> set[int]:
        rows = conn.execute(
            "SELECT id, reminder_id FROM doses WHERE tracker_id = ? AND status = 'due'", (tracker_id,)
        ).fetchall()
        conn.execute(
            "UPDATE doses SET status = 'cancelled', resolved_at = ?, resolved_by = 'settings' "
            "WHERE tracker_id = ? AND status = 'due'",
            (iso(now), tracker_id),
        )
        return {r["reminder_id"] for r in rows if r["reminder_id"]}

    def _schedule_for(self, conn, tracker_id: int) -> dict:
        row = conn.execute("SELECT settings FROM schedules WHERE tracker_id = ?", (tracker_id,)).fetchone()
        return schedule_settings(json.loads(row["settings"]) if row else None)

    def _person_for(self, conn, user_id: str) -> dict:
        row = conn.execute("SELECT settings FROM person_settings WHERE user_id = ?", (user_id,)).fetchone()
        return person_settings(json.loads(row["settings"]) if row else None)

    def linked_entities(self) -> set[str]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT settings FROM schedules WHERE enabled = 1").fetchall()
        return {e for r in rows if (e := schedule_settings(json.loads(r["settings"]))["linked_entity"])}
