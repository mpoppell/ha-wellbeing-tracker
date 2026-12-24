"""Delivery (engine)
For: where a notification goes (which phones, whether you're home), sending it, test sends, and the inbox.
Remember: every notification goes out through _send_to."""

from __future__ import annotations

from ..schedule import amount_at
from ..schedule import is_paused
from ..trackers import ValidationError
from .basics import ACTION_PREFIX, EVENT_TYPE, _join, amount_text, dose_quantity, iso, log, parse


class DeliveryPart:
    async def _notify(self, user_id: str, payload: dict, force: bool = False) -> None:
        person = self.get_person(user_id)
        clearing = payload.get("message") == "clear_notification"
        title = payload.get("title") or ""
        # While reminders are paused nothing new arrives, but old ones can still be cleared.
        if not force and not clearing and is_paused(person, self.clock()):
            log.info("Not sent '%s': reminders are paused until %s", title, person["paused_until"])
            self._delivery(user_id, title, "paused", f"Reminders paused until {person['paused_until']}")
            return
        if not person["devices"] and not clearing:
            log.info("Not sent '%s': nowhere chosen to send reminders", title)
            self._delivery(user_id, title, "nowhere", "No devices chosen in Settings, Where reminders go")
            return
        for target in person["devices"]:
            try:
                ok = await self._send_to(target, payload, clearing)
                if not clearing:
                    log.info("Sent '%s' to %s%s", title, target, "" if ok is not False else " (Home Assistant refused it)")
                    self._delivery(user_id, title, "sent" if ok is not False else "failed", target)
            except Exception as err:
                log.exception("Sending to %s failed", target)
                self._delivery(user_id, title, "failed", f"{target}: {err}")

    def _delivery(self, user_id: str, title: str, result: str, detail: str) -> None:
        """The last notification each person was sent, and what happened, for Home Assistant to show."""
        self.last_delivery[user_id] = {"at": iso(self.clock()), "title": title, "result": result, "detail": detail}

    async def _send_to(self, target: str, payload: dict, clearing: bool) -> None:
        """Companion app phones get everything, including buttons. Anything else that can receive a
        notification gets the words, with a pointer to the app, since it can't show buttons."""
        if target.startswith("mobile_app_"):
            return await self.ha.call_service("notify", target, payload)
        data = payload.get("data") or {}
        tag = data.get("tag")
        if target == "persistent_notification":
            if clearing:
                if tag:
                    await self.ha.call_service("persistent_notification", "dismiss", {"notification_id": tag})
                return
        elif clearing:
            return  # other services can't take a notification back
        actions = data.get("actions") or []
        if actions and all("_UNDO_" in a.get("action", "") for a in actions):
            return  # an "Undo" offer is no use without its button
        message = payload.get("message", "")
        if actions:
            message += "\nOpen Wellbeing to answer."
        if target == "persistent_notification":
            await self.ha.call_service("persistent_notification", "create", {
                "title": payload.get("title"), "message": message, **({"notification_id": tag} if tag else {})})
        elif target.startswith("notify."):
            await self.ha.call_service("notify", "send_message",
                                       {"entity_id": target, "title": payload.get("title"), "message": message})
        else:
            await self.ha.call_service("notify", target, {"title": payload.get("title"), "message": message})

    async def _fire(self, user_id: str, rid: int | None, stage: str, infos: list[dict],
                    kind: str = "medication") -> None:
        with self.db.connect() as conn:
            u = conn.execute("SELECT display_name, username FROM users WHERE id = ?", (user_id,)).fetchone()
        await self.ha.fire_event(EVENT_TYPE, {
            "type": kind,
            "user_id": user_id,
            "person": (u["display_name"] or u["username"]) if u else None,
            "reminder_id": rid,
            "stage": stage,
            "medications": [i["name"] for i in infos] if kind in ("medication", "supply") else [],
            "due": infos[0]["time"] if infos else None,
            "paused": is_paused(self.get_person(user_id), self.clock()),
        })

    async def _announce(self, user_id: str, infos: list[dict]) -> None:
        person = self.get_person(user_id)
        if not person["speakers"] or not person["tts_entity"] or is_paused(person, self.clock()):
            return
        if person["announce_only_home"]:
            if not await self._is_home(user_id, person):
                return
        with self.db.connect() as conn:
            u = conn.execute("SELECT display_name, username FROM users WHERE id = ?", (user_id,)).fetchone()
        first = ((u["display_name"] or u["username"] or "") if u else "").split(" ")[0]
        message = f"{first + ', ' if first else ''}it's time for your {_join([i['name'] for i in infos])}."
        await self.ha.call_service("tts", "speak", {
            "entity_id": person["tts_entity"],
            "media_player_entity_id": person["speakers"],
            "message": message,
        })

    async def _is_home(self, user_id: str, person: dict) -> bool:
        states = await self.ha.get_states()
        for s in states:
            eid = s.get("entity_id", "")
            if not eid.startswith("person."):
                continue
            if person["person_entity"] == eid or (
                not person["person_entity"] and s.get("attributes", {}).get("user_id") == user_id
            ):
                return s.get("state") == "home"
        return True  # no linked person: don't block the announcement

    async def send_test(self, user_id: str) -> int:
        person = self.get_person(user_id)
        if not person["devices"]:
            raise ValidationError("Choose at least one phone first")
        await self._notify(user_id, force=True, payload={
            "title": "Wellbeing reminders are working",
            "message": "This is how medication reminders will arrive.",
            "data": {"tag": "wbt-test", "channel": "Medication reminders", "importance": "high",
                     "notification_icon": "mdi:pill", "timeout": 120,
                     **({"clickAction": self.panel_path} if self.panel_path else {})},
        })
        return len(person["devices"])

    async def send_preview(self, user_id: str, tracker_id: int) -> int:
        """Send one example of a medication's reminder, exactly as it will look."""
        person = self.get_person(user_id)
        if not person["devices"]:
            raise ValidationError("Choose at least one phone first")
        tracker = self.db.get_tracker(user_id, tracker_id)
        if tracker["kind"] != "medication":
            raise ValidationError("Reminders are for medications")
        s = self.get_schedule(user_id, tracker_id)["settings"]
        cfg = tracker["config"]
        first = s["times"][0] if s["mode"] == "times" and s["times"] else self.clock().astimezone(self.tz).strftime("%H:%M")
        quantity = dose_quantity(cfg, amount_at(s, first) if s["mode"] == "times" else None)
        info = {"name": tracker["name"], "amount": amount_text(cfg, quantity), "notes": cfg.get("notes") or "",
                "because": None, "time": first, "latest": s["latest_time"]}
        payload = self._render({"id": 0, "kind": "dose"}, [info], person, 1, escalate=False, alarm=False)
        payload["message"] += "\n(A test. The buttons won't log anything.)"
        payload["data"]["tag"] = "wbt-preview"
        payload["data"]["persistent"] = False
        payload["data"]["sticky"] = False
        await self._notify(user_id, payload, force=True)
        return len(person["devices"])

    def inbox(self, user_id: str) -> list[dict]:
        """Reminders waiting for an answer, with the same words and buttons as on the phone,
        plus supply warnings."""
        now = self.clock()
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? AND status IN ('active', 'snoozed') AND sends > 0 "
                "AND kind IN ('dose', 'last_call', 'checkin', 'hydration') ORDER BY due_at",
                (user_id,),
            ).fetchall()
        items = []
        for r in rows:
            payload = self._preview(r["id"], now)
            if not payload:
                continue
            actions = []
            for a in payload.get("data", {}).get("actions", []):
                verb = a["action"][len(ACTION_PREFIX):].rsplit("_", 1)[0]
                actions.append({"verb": verb, "label": a["title"], "reason": a.get("behavior") == "textInput"})
            items.append({
                "id": r["id"], "kind": r["kind"], "title": payload["title"],
                "message": payload["message"].replace("\nOpen Wellbeing to answer.", ""),
                "actions": actions,
                "snoozed_until": parse(r["next_at"]).astimezone(self.tz).strftime("%H:%M")
                if r["status"] == "snoozed" and r["next_at"] else None,
                "since": parse(r["due_at"]).astimezone(self.tz).strftime("%H:%M") if r["due_at"] else None,
            })
        for sup in self.supply_overview(user_id):
            for alert in sup["status"]["alerts"]:
                items.append({"id": f"supply-{sup['tracker_id']}-{alert['kind']}", "kind": "supply",
                              "tracker_id": sup["tracker_id"], "level": alert["level"],
                              "title": alert["text"], "message": "", "actions": []})
        return items

    def delivery_status(self, user_id: str) -> dict:
        """Where reminders go and whether anything would stop them, plus the last one sent."""
        person = self.get_person(user_id)
        now = self.clock()
        return {
            "devices": person["devices"],
            "paused_until": person["paused_until"] if is_paused(person, now) else None,
            "quiet_hours": f"{person['quiet']['start']}-{person['quiet']['end']}" if person["quiet"]["enabled"] else None,
            "last": self.last_delivery.get(user_id),
        }
