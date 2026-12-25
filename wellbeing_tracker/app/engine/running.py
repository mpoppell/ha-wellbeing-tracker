"""Running (engine)
For: the engine's loop: each tick, Home Assistant events, and writing logged entries out.
Remember: tick runs often, and does only what's due by now."""

from __future__ import annotations

from datetime import datetime
import asyncio
from .basics import ACTION_PREFIX, Outbox, SOURCE_SYNC_EVERY, log


class RunningPart:
    async def run(self, interval: float = 15) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Reminder check failed")
            await asyncio.sleep(interval)

    async def tick(self) -> None:
        if self.handed_over:
            return  # Stimworld sends the reminders now
        try:
            await self._read_conditions(self.clock())
        except Exception:
            log.exception("Reading wake-up and condition sensors failed")
        lists = await self._read_dose_lists()
        async with self.lock:
            now = self.clock()
            out = Outbox()
            with self.db.connect() as conn:
                self._generate(conn, now)
                self._activate(conn, now, out)
                self._last_calls(conn, now, out)
                self._expire(conn, now, out)
                self._generate_checkins(conn, now)
                self._activate_checkins(conn, now, out)
                self._expire_checkins(conn, now, out)
                self._hydration(conn, now, out)
                self._good_things(conn, now, out)
                self._supply_alerts(conn, now, out)
                self._supply_todos(conn, now, out, lists)
                self._dose_todos(conn, now, out, lists)
            await self._flush(out)
            await self._send_due(now)
        if self._next_source_sync is None or now >= self._next_source_sync:
            first = self._next_source_sync is None
            self._next_source_sync = now + SOURCE_SYNC_EVERY
            try:
                await self.sync_sources()
                # After a start (or an update), look back as far as Home Assistant keeps history,
                # so a fix in how nights are read reaches recent nights too. Then just the last few.
                await self.sync_nights(days=10 if first else 3)
            except Exception:
                log.exception("Filling in from Home Assistant failed")

    def _local_today(self, now: datetime):
        return now.astimezone(self.tz).date()

    async def handle_event(self, event_type: str, data: dict) -> None:
        if event_type == "mobile_app_notification_action":
            action = str(data.get("action") or "")
            if not action.startswith(ACTION_PREFIX) or self.handed_over:
                return  # once handed over, Stimworld answers these
            verb, _, rid = action[len(ACTION_PREFIX):].rpartition("_")
            if not rid.isdigit():
                return
            await self.answer_reminder(int(rid), verb, data.get("reply_text"), source="notification")
        elif event_type == "state_changed":
            entity = data.get("entity_id", "")
            if not entity.startswith("input_boolean."):
                return
            old = (data.get("old_state") or {}).get("state")
            new = (data.get("new_state") or {}).get("state")
            if old == "off" and new == "on":
                await self.toggle_turned_on(entity)

    async def entry_changed(self, user_id: str, entry_id: int) -> None:
        """A logged dose's time changed: reminders timed from it are worked out again."""
        async with self.lock:
            with self.db.connect() as conn:
                conn.execute(
                    "DELETE FROM doses WHERE user_id = ? AND anchor_entry_id = ? AND status = 'scheduled'",
                    (user_id, entry_id),
                )
        await self.tick()

    async def _flush(self, out: Outbox) -> None:
        for call in out.calls:
            kind = call[0]
            try:
                if kind == "notify":
                    await self._notify(call[1], call[2])
                elif kind == "clear":
                    await self._notify(call[1], {"message": "clear_notification", "data": {"tag": call[2]}})
                elif kind == "event":
                    await self._fire(call[1], call[2], call[3], call[4], call[5] if len(call) > 5 else "medication")
                elif kind == "toggle":
                    self._toggle_echo[call[1]] = self.clock()
                    await self.ha.call_service("input_boolean", "turn_on" if call[2] else "turn_off",
                                               {"entity_id": call[1]})
                elif kind == "set_time":
                    await self.ha.call_service("input_datetime", "set_datetime", {
                        "entity_id": call[1], "datetime": call[2].strftime("%Y-%m-%d %H:%M:%S")})
                elif kind == "announce":
                    await self._announce(call[1], call[3])
                elif kind == "todo":
                    data = {k: v for k, v in call[3].items() if v not in (None, "")}
                    await self.ha.call_service("todo", call[2], {"entity_id": call[1], **data})
            except Exception:
                log.exception("Home Assistant call %s failed", kind)
