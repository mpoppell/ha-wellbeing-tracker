"""The reminder engine.

Every few seconds `tick()`:
  1. creates doses for today and tomorrow from each enabled medication schedule,
  2. turns doses that have reached their time into "due" (or straight to "taken"
     if the person already logged it early), grouping doses due at the same time
     into one reminder,
  3. moves doses past their latest time into a single "last call" reminder,
  4. marks doses from earlier days (or superseded by a newer dose) as missed,
  5. sends or repeats reminders whose time has come, escalating if set up to.

People answer from a notification button, the Due now card, the Check-in
screen, or a linked Home Assistant toggle. All of them end up in the same
`_resolve()` so every path clears the notification everywhere and fires the
same Home Assistant events.

All times in the database are UTC ISO strings, so they sort and compare as text.
"""

from __future__ import annotations

import asyncio
import json
import os
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .db import Database, NotFound
from .schedule import (
    amount_at,
    describe_time,
    due_times,
    first_unplug,
    in_quiet_hours,
    is_paused,
    nag_params,
    number_for_day,
    runs_on,
    normalise_person_settings,
    normalise_schedule,
    person_settings,
    schedule_settings,
)
from . import encourage
from . import sleep as sleepdata
from .supply import by_script, normalise_supply, record_supply, status as supply_status, supply_periods, supply_settings
from .trackers import ValidationError

log = logging.getLogger(__name__)

SOURCE_SYNC_EVERY = timedelta(minutes=15)
CONDITIONS_EVERY = timedelta(minutes=1)  # how often to re-read wake-up and "only on days when" sensors

FRACTIONS = {0.25: "¼", 0.5: "½", 0.75: "¾"}


def fmt_quantity(q: float) -> str:
    """0.5 -> "½", 1.5 -> "1½", 2 -> "2", 0.3 -> "0.3"."""
    whole = int(q)
    frac = round(q - whole, 3)
    if frac == 0:
        return str(whole)
    if frac in FRACTIONS:
        return (str(whole) if whole else "") + FRACTIONS[frac]
    return f"{q:g}"


def _fmt(n) -> str:
    n = float(n)
    return str(int(n)) if n == int(n) else f"{round(n, 3):g}"


def dose_quantity(cfg: dict, quantity) -> float | int:
    """How many to take: the amount set for this time, or the medication's usual number."""
    q = quantity if quantity is not None else (cfg.get("quantity") or 1)
    q = float(q)
    return int(q) if q == int(q) else q


def amount_text(cfg: dict, quantity) -> str:
    """ "100 mcg" for one dose, "½ dose (50 mcg)" or "2 tablets (60 mg)" otherwise."""
    strength, unit = cfg.get("dose"), (cfg.get("unit") or "").strip()
    if quantity == 1:
        return f"{_fmt(strength)} {unit}".strip() if strength not in (None, "") else ""
    word = cfg.get("counted_as") or "dose"
    if quantity > 1:
        word = word + ("es" if word.endswith(("s", "x", "ch", "sh")) else "s")
    text = f"{fmt_quantity(quantity)} {word}"
    if strength not in (None, ""):
        text += f" ({_fmt(float(strength) * quantity)} {unit})".replace(" )", ")")
    return text

EVENT_TYPE = "wellbeing_tracker_reminder"
ACTION_PREFIX = "WBT_"
UNDO_WINDOW = timedelta(minutes=15)
TOGGLE_ECHO = timedelta(seconds=30)


ESTIMATES = ("awake_switch", "home", "android")  # nights worked out rather than tracked: replaced as data changes
# SQL for Engine.SLEEP_PRIORITY, to compare two rows' sources ({} is the table alias)
RANK_SQL = ("(CASE {0}.source WHEN 'sleep_as_android' THEN 1 WHEN 'awake_switch' THEN 2 "
            "WHEN 'home' THEN 3 WHEN 'android' THEN 4 ELSE 9 END)")


def guess_charger(devices: list[str], states: list[dict]) -> str | None:
    """The charging sensor of the phone reminders go to: notify.mobile_app_s26u has
    binary_sensor.<anything>s26u_is_charging."""
    ids = sorted(s.get("entity_id", "") for s in states)
    for device in devices:
        slug = device.removeprefix("notify.").removeprefix("mobile_app_")
        if not slug:
            continue
        found = next((i for i in ids if i.startswith("binary_sensor.") and i.endswith(f"{slug}_is_charging")), None)
        if found:
            return found
    return None


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


@dataclass
class Outbox:
    """Home Assistant calls collected while the database is locked, sent afterwards."""

    calls: list[tuple] = field(default_factory=list)

    def add(self, kind: str, *args) -> None:
        self.calls.append((kind, *args))


class Engine:
    def __init__(
        self,
        db: Database,
        ha,
        tz: ZoneInfo | None = None,
        panel_path: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.ha = ha
        self.tz = tz or ZoneInfo("UTC")
        self.panel_path = panel_path
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = asyncio.Lock()
        self.last_delivery: dict[str, dict] = {}
        self._toggle_echo: dict[str, datetime] = {}
        self._next_source_sync: datetime | None = None
        self._ha_states: dict[str, dict] = {}   # states that wake-up and "only when" schedules need
        self._conditions_at: datetime | None = None
        self._wake_seen: dict[str, str] = {}    # user -> charger last_changed already looked at
        self._wake_guess: dict[str, str] = {}   # user -> charging sensor found from their phone
        self._wake_warned: set[tuple[str, str]] = set()  # (user, day) already told there's no charger

    # ================= settings =================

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

    # ================= main loop =================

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

    def _generate(self, conn, now: datetime) -> None:
        today = self._local_today(now)
        rows = conn.execute(
            "SELECT s.* FROM schedules s JOIN trackers t ON t.id = s.tracker_id "
            "WHERE s.enabled = 1 AND t.hidden = 0"
        ).fetchall()
        for row in rows:
            s = schedule_settings(json.loads(row["settings"]))
            if s["mode"] == "after":
                self._generate_after(conn, row, s, now)
                continue
            if s["mode"] == "wake":
                self._generate_wake(conn, row, s, now)
                continue
            # "Only on days when": decided for today only, once the day's number is known.
            days = (today,) if s.get("only_when") else (today, today + timedelta(days=1))
            if s.get("only_when") and not self._condition_met(s, today):
                continue
            for day in days:
                for hhmm, due, latest in due_times(s, day, self.tz):
                    if iso(due) < row["active_from"]:
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO doses (user_id, tracker_id, due_at, local_day, local_time,
                                                     latest_at, status, quantity)
                        VALUES (?, ?, ?, ?, ?, ?, 'scheduled', ?)
                        """,
                        (row["user_id"], row["tracker_id"], iso(due), day.isoformat(), hhmm,
                         iso(latest) if latest else None, amount_at(s, hhmm)),
                    )

    # ================= when I wake up, and only on some days =================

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

    def _generate_after(self, conn, row, s: dict, now: datetime) -> None:
        """Doses timed from when another dose was actually taken, e.g. Dex 7 hours after Vyvanse."""
        tid = row["tracker_id"]
        today = self._local_today(now)
        # A dose whose anchor was undone or deleted no longer applies.
        conn.execute(
            "DELETE FROM doses WHERE tracker_id = ? AND derived = 1 AND status = 'scheduled' "
            "AND anchor_entry_id IS NULL",
            (tid,),
        )
        offsets = {r["tracker_id"]: r["minutes"] for r in s["after"]}
        if not offsets:
            return
        marks = ",".join("?" * len(offsets))
        entries = conn.execute(
            f"""
            SELECT e.id, e.tracker_id, e.logged_at FROM entries e
            WHERE e.user_id = ? AND e.tracker_id IN ({marks}) AND e.day >= ?
              AND NOT EXISTS (SELECT 1 FROM doses d WHERE d.tracker_id = ? AND d.anchor_entry_id = e.id)
            ORDER BY e.logged_at
            """,
            (row["user_id"], *offsets, (today - timedelta(days=1)).isoformat(), tid),
        ).fetchall()
        # Only time from doses taken since the last answered one, so an old log can't
        # produce a reminder that's already overdue. A dose taken early still counts.
        last = conn.execute(
            "SELECT due_at FROM doses WHERE tracker_id = ? AND status IN ('taken', 'skipped', 'missed') "
            "ORDER BY due_at DESC LIMIT 1",
            (tid,),
        ).fetchone()
        linked = {r[0] for r in conn.execute(
            "SELECT entry_id FROM doses WHERE tracker_id = ? AND entry_id IS NOT NULL", (tid,))}
        for e in entries:
            logged = parse(e["logged_at"])
            if last and e["id"] not in linked and logged < parse(last["due_at"]):
                continue
            due = logged + timedelta(minutes=offsets[e["tracker_id"]])
            if iso(due) < row["active_from"]:
                continue
            local = due.astimezone(self.tz)
            day = local.date()
            if day not in (today, today + timedelta(days=1)):
                continue
            latest = None
            if s["latest_time"]:
                h, m = map(int, s["latest_time"].split(":"))
                latest = datetime.combine(day, time(h, m), self.tz)
                if due >= latest:
                    continue  # too late in the day to start another
            pending = conn.execute(
                "SELECT 1 FROM doses WHERE tracker_id = ? AND status IN ('scheduled', 'due') LIMIT 1", (tid,)
            ).fetchone()
            if pending:
                continue  # one at a time: the next is timed from whenever this one is taken
            if s["max_per_day"]:
                count = conn.execute(
                    "SELECT COUNT(*) FROM doses WHERE tracker_id = ? AND derived = 1 AND local_day = ? "
                    "AND status != 'cancelled'",
                    (tid, day.isoformat()),
                ).fetchone()[0]
                if count >= s["max_per_day"]:
                    continue
            conn.execute(
                """
                INSERT OR IGNORE INTO doses (user_id, tracker_id, due_at, local_day, local_time, latest_at,
                                             status, derived, anchor_entry_id)
                VALUES (?, ?, ?, ?, ?, ?, 'scheduled', 1, ?)
                """,
                (row["user_id"], tid, iso(due), day.isoformat(), local.strftime("%H:%M"),
                 iso(latest) if latest else None, e["id"]),
            )

    def _schedule_for(self, conn, tracker_id: int) -> dict:
        row = conn.execute("SELECT settings FROM schedules WHERE tracker_id = ?", (tracker_id,)).fetchone()
        return schedule_settings(json.loads(row["settings"]) if row else None)

    def _person_for(self, conn, user_id: str) -> dict:
        row = conn.execute("SELECT settings FROM person_settings WHERE user_id = ?", (user_id,)).fetchone()
        return person_settings(json.loads(row["settings"]) if row else None)

    def _logged_early(self, conn, dose, now: datetime) -> int | None:
        """An unlinked medication entry logged in the early window before this dose, if any."""
        s = self._schedule_for(conn, dose["tracker_id"])
        start = parse(dose["due_at"]) - timedelta(minutes=s["early_window"])
        candidates = conn.execute(
            """
            SELECT e.id, e.logged_at FROM entries e
            WHERE e.tracker_id = ? AND e.user_id = ?
              AND NOT EXISTS (SELECT 1 FROM doses d WHERE d.entry_id = e.id)
            ORDER BY e.logged_at
            """,
            (dose["tracker_id"], dose["user_id"]),
        ).fetchall()
        for c in candidates:
            when = parse(c["logged_at"])
            if start <= when <= now:
                return c["id"]
        return None

    def _activate(self, conn, now: datetime, out: Outbox) -> None:
        today = self._local_today(now).isoformat()
        doses = conn.execute(
            "SELECT * FROM doses WHERE status = 'scheduled' AND due_at <= ? ORDER BY due_at",
            (iso(now),),
        ).fetchall()
        for dose in doses:
            if dose["local_day"] < today:
                conn.execute(
                    "UPDATE doses SET status = 'missed', resolved_at = ?, resolved_by = 'auto' WHERE id = ?",
                    (iso(now), dose["id"]),
                )
                continue
            early = self._logged_early(conn, dose, now)
            if early:
                conn.execute(
                    "UPDATE doses SET status = 'taken', entry_id = ?, resolved_at = ?, resolved_by = 'early' "
                    "WHERE id = ?",
                    (early, iso(now), dose["id"]),
                )
                continue
            # An older dose of the same medication still waiting is now missed.
            older = conn.execute(
                "SELECT id, reminder_id FROM doses WHERE tracker_id = ? AND status = 'due' AND due_at < ?",
                (dose["tracker_id"], dose["due_at"]),
            ).fetchall()
            for o in older:
                self._mark_missed(conn, o["id"], now, out)
            person = self._person_for(conn, dose["user_id"])
            rid = None
            if person["group_doses"]:
                r = conn.execute(
                    "SELECT id FROM reminders WHERE user_id = ? AND kind = 'dose' AND due_at = ? "
                    "AND status IN ('active', 'snoozed')",
                    (dose["user_id"], dose["due_at"]),
                ).fetchone()
                rid = r["id"] if r else None
            if rid is None:
                cur = conn.execute(
                    "INSERT INTO reminders (user_id, kind, due_at, status, next_at, created_at, updated_at) "
                    "VALUES (?, 'dose', ?, 'active', ?, ?, ?)",
                    (dose["user_id"], dose["due_at"], iso(now), iso(now), iso(now)),
                )
                rid = cur.lastrowid
            else:
                # joining a reminder that may already have gone out: send it again now
                conn.execute("UPDATE reminders SET next_at = ? WHERE id = ? AND sends = 0", (iso(now), rid))
            conn.execute("UPDATE doses SET status = 'due', reminder_id = ? WHERE id = ?", (rid, dose["id"]))
            for o in older:
                if o["reminder_id"]:
                    self._rerender(conn, o["reminder_id"], now, out)

    def _last_calls(self, conn, now: datetime, out: Outbox) -> None:
        """Doses past their latest time leave their reminder for one 'skip or take anyway?' question."""
        doses = conn.execute(
            """
            SELECT d.* FROM doses d JOIN reminders r ON r.id = d.reminder_id
            WHERE d.status = 'due' AND d.latest_at IS NOT NULL AND d.latest_at <= ? AND r.kind = 'dose'
            ORDER BY d.latest_at
            """,
            (iso(now),),
        ).fetchall()
        touched: set[int] = set()
        for dose in doses:
            person = self._person_for(conn, dose["user_id"])
            rid = None
            if person["group_doses"]:
                r = conn.execute(
                    "SELECT id FROM reminders WHERE user_id = ? AND kind = 'last_call' AND due_at = ? "
                    "AND status = 'active' AND sends = 0",
                    (dose["user_id"], dose["latest_at"]),
                ).fetchone()
                rid = r["id"] if r else None
            if rid is None:
                cur = conn.execute(
                    "INSERT INTO reminders (user_id, kind, due_at, status, next_at, created_at, updated_at) "
                    "VALUES (?, 'last_call', ?, 'active', ?, ?, ?)",
                    (dose["user_id"], dose["latest_at"], iso(now), iso(now), iso(now)),
                )
                rid = cur.lastrowid
            touched.add(dose["reminder_id"])
            conn.execute("UPDATE doses SET reminder_id = ? WHERE id = ?", (rid, dose["id"]))
        for old in touched:
            self._rerender(conn, old, now, out)

    def _expire(self, conn, now: datetime, out: Outbox) -> None:
        today = self._local_today(now).isoformat()
        stale = conn.execute(
            "SELECT id, reminder_id FROM doses WHERE status = 'due' AND local_day < ?", (today,)
        ).fetchall()
        rids = set()
        for d in stale:
            self._mark_missed(conn, d["id"], now, out)
            if d["reminder_id"]:
                rids.add(d["reminder_id"])
        for rid in rids:
            self._rerender(conn, rid, now, out)

    def _mark_missed(self, conn, dose_id: int, now: datetime, out: Outbox) -> None:
        conn.execute(
            "UPDATE doses SET status = 'missed', resolved_at = ?, resolved_by = 'auto' WHERE id = ?",
            (iso(now), dose_id),
        )
        dose = conn.execute("SELECT * FROM doses WHERE id = ?", (dose_id,)).fetchone()
        out.add("event", dose["user_id"], dose["reminder_id"], "missed", [self._dose_info(conn, dose)])

    # ================= sending =================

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

    # ================= answering =================

    async def handle_event(self, event_type: str, data: dict) -> None:
        if event_type == "mobile_app_notification_action":
            action = str(data.get("action") or "")
            if not action.startswith(ACTION_PREFIX):
                return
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
        # sending again happens on the next tick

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

    def linked_entities(self) -> set[str]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT settings FROM schedules WHERE enabled = 1").fetchall()
        return {e for r in rows if (e := schedule_settings(json.loads(r["settings"]))["linked_entity"])}

    # ================= what's due (for the app) =================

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

    # ================= check-in reminders =================

    def _generate_checkins(self, conn, now: datetime) -> None:
        today = self._local_today(now)
        for row in conn.execute("SELECT user_id, settings FROM person_settings").fetchall():
            p = person_settings(json.loads(row["settings"]))
            c = p["checkins"]
            if not c["enabled"] or not p["checkins_from"]:
                continue
            rule = {"days": c["days"], "times": c["times"], "latest_time": None}
            for day in (today, today + timedelta(days=1)):
                for hhmm, due, _ in due_times(rule, day, self.tz):
                    if iso(due) < p["checkins_from"]:
                        continue
                    conn.execute(
                        "INSERT OR IGNORE INTO checkins (user_id, due_at, local_day, local_time, status) "
                        "VALUES (?, ?, ?, ?, 'scheduled')",
                        (row["user_id"], iso(due), day.isoformat(), hhmm),
                    )

    def _activate_checkins(self, conn, now: datetime, out: Outbox) -> None:
        today = self._local_today(now).isoformat()
        rows = conn.execute(
            "SELECT * FROM checkins WHERE status = 'scheduled' AND due_at <= ? ORDER BY due_at", (iso(now),)
        ).fetchall()
        for ck in rows:
            c = self._person_for(conn, ck["user_id"])["checkins"]
            if ck["local_day"] < today or not c["enabled"]:
                self._end_checkin(conn, ck, "expired", now, "auto", out, quiet=True)
                continue
            if c["skip_if_recent"]:
                since = iso(parse(ck["due_at"]) - timedelta(minutes=c["skip_if_recent"]))
                recent = conn.execute(
                    "SELECT 1 FROM entries WHERE user_id = ? AND source = 'app' AND created_at >= ? LIMIT 1",
                    (ck["user_id"], since),
                ).fetchone()
                if recent:
                    self._end_checkin(conn, ck, "done", now, "early", out, quiet=True)
                    continue
            # An earlier check-in still waiting gives way to this one.
            for old in conn.execute(
                "SELECT * FROM checkins WHERE user_id = ? AND status = 'due'", (ck["user_id"],)
            ).fetchall():
                self._end_checkin(conn, old, "expired", now, "auto", out)
            cur = conn.execute(
                "INSERT INTO reminders (user_id, kind, due_at, status, next_at, created_at, updated_at) "
                "VALUES (?, 'checkin', ?, 'active', ?, ?, ?)",
                (ck["user_id"], ck["due_at"], iso(now), iso(now), iso(now)),
            )
            conn.execute("UPDATE checkins SET status = 'due', reminder_id = ? WHERE id = ?", (cur.lastrowid, ck["id"]))

    def _expire_checkins(self, conn, now: datetime, out: Outbox) -> None:
        today = self._local_today(now).isoformat()
        for ck in conn.execute("SELECT * FROM checkins WHERE status = 'due'").fetchall():
            c = self._person_for(conn, ck["user_id"])["checkins"]
            too_old = parse(ck["due_at"]) + timedelta(minutes=c["expire_after"]) <= now
            if not c["enabled"] or ck["local_day"] < today or too_old:
                self._end_checkin(conn, ck, "expired", now, "auto", out)

    def _end_checkin(self, conn, ck, status: str, now: datetime, by: str, out: Outbox,
                     quiet: bool = False, entry_id: int | None = None) -> None:
        conn.execute(
            "UPDATE checkins SET status = ?, resolved_at = ?, resolved_by = ?, entry_id = COALESCE(?, entry_id) "
            "WHERE id = ?",
            (status, iso(now), by, entry_id, ck["id"]),
        )
        if ck["reminder_id"]:
            r = conn.execute("SELECT * FROM reminders WHERE id = ?", (ck["reminder_id"],)).fetchone()
            if r and r["status"] in ("active", "snoozed"):
                self._close(conn, r, now, out)
        if not quiet:
            stage = {"done": "checked_in", "skipped": "skipped", "expired": "expired"}[status]
            out.add("event", ck["user_id"], ck["reminder_id"], stage,
                    [{"name": "Check-in", "time": ck["local_time"]}], "checkin")

    def _mood_tracker(self, conn, user_id: str):
        row = conn.execute(
            "SELECT * FROM trackers WHERE user_id = ? AND key = 'mood' AND kind = 'rating' AND hidden = 0",
            (user_id,),
        ).fetchone()
        return dict(row, config=json.loads(row["config"])) if row else None

    @staticmethod
    def _mood_choices(mood: dict) -> list[tuple[int, str]]:
        """Three quick answers that fit Android's three buttons: good, middle, bad."""
        cfg = mood["config"]
        lo, hi = cfg["min"], cfg["max"]
        # roughly three-quarters, half and a quarter of the way up the scale
        values = [int(lo + (hi - lo) * f + 0.5) for f in (0.75, 0.5, 0.25)]
        labels = cfg.get("labels") or []
        out = []
        for v in dict.fromkeys(values):
            out.append((v, labels[v - lo] if labels else str(v)))
        return out

    def _send_checkin(self, conn, r, now: datetime, out: Outbox) -> None:
        ck = conn.execute("SELECT * FROM checkins WHERE reminder_id = ?", (r["id"],)).fetchone()
        if not ck or ck["status"] != "due":
            self._close(conn, r, now, out)
            return
        person = self._person_for(conn, r["user_id"])
        c = person["checkins"]
        sends = r["sends"] + 1
        rid = r["id"]
        mood = self._mood_tracker(conn, r["user_id"]) if c["buttons"] == "mood" else None
        data = {
            "tag": self._tag(rid),
            "group": "wellbeing-checkins",
            "channel": "Check-in reminders",
            "importance": "default",
            "notification_icon": "mdi:emoticon-happy-outline",
            "color": "#2c5d86",
        }
        if self.panel_path:
            data["clickAction"] = self.panel_path
        if mood:
            message = "How are you feeling? Tap one to log your mood."
            data["actions"] = [{"action": f"{ACTION_PREFIX}MOOD_{v}_{rid}", "title": label}
                               for v, label in self._mood_choices(mood)]
        else:
            message = "How are you feeling? Tap to fill in your check-in."
            data["actions"] = [
                {"action": f"{ACTION_PREFIX}SNOOZE_{rid}", "title": f"Snooze {person['snooze_minutes']} min"},
                {"action": f"{ACTION_PREFIX}SKIP_{rid}", "title": "Not now"},
            ]
        title = "Time to check in" if sends == 1 else "Reminder: time to check in"
        out.add("notify", r["user_id"], {"title": title, "message": message, "data": data})
        out.add("event", r["user_id"], rid, "sent" if sends == 1 else "repeated",
                [{"name": "Check-in", "time": ck["local_time"]}], "checkin")
        every, repeats = nag_params(c)
        exhausted = every is None or (repeats is not None and sends - 1 >= repeats)
        conn.execute(
            "UPDATE reminders SET sends = ?, status = 'active', next_at = ?, updated_at = ? WHERE id = ?",
            (sends, None if exhausted else iso(now + timedelta(minutes=every)), iso(now), rid),
        )

    def _answer_checkin(self, conn, r, verb: str, now: datetime, source: str, out: Outbox) -> None:
        ck = conn.execute("SELECT * FROM checkins WHERE reminder_id = ?", (r["id"],)).fetchone()
        if not ck or ck["status"] != "due":
            out.add("clear", r["user_id"], self._tag(r["id"]))
            return
        person = self._person_for(conn, r["user_id"])
        if verb == "SNOOZE":
            until = now + timedelta(minutes=person["snooze_minutes"])
            conn.execute(
                "UPDATE reminders SET status = 'snoozed', next_at = ?, updated_at = ? WHERE id = ?",
                (iso(until), iso(now), r["id"]),
            )
            out.add("clear", r["user_id"], self._tag(r["id"]))
            out.add("event", r["user_id"], r["id"], "snoozed", [{"name": "Check-in", "time": ck["local_time"]}], "checkin")
            return
        conn.execute("UPDATE reminders SET answered_at = ? WHERE id = ?", (iso(now), r["id"]))
        if verb == "SKIP":
            self._end_checkin(conn, ck, "skipped", now, source, out)
            return
        if not verb.startswith("MOOD_"):
            return
        mood = self._mood_tracker(conn, r["user_id"])
        try:
            value = int(verb[len("MOOD_"):])
        except ValueError:
            return
        if not mood or not mood["config"]["min"] <= value <= mood["config"]["max"]:
            self._end_checkin(conn, ck, "done", now, source, out)
            return
        local = now.astimezone(self.tz)
        cur = conn.execute(
            """
            INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'notification', ?, ?)
            """,
            (r["user_id"], mood["id"], local.date().isoformat(), local.isoformat(timespec="seconds"),
             value, iso(now), iso(now)),
        )
        self._end_checkin(conn, ck, "done", now, source, out, entry_id=cur.lastrowid)
        if person["undo"]:
            labels = mood["config"].get("labels") or []
            label = labels[value - mood["config"]["min"]] if labels else str(value)
            out.add("notify", r["user_id"], {
                "title": f"Mood logged: {label}",
                "message": "Open the app to add more, or tap Undo if that was a mistake.",
                "data": {
                    "tag": f"wbt-undo-{r['id']}",
                    "group": "wellbeing-checkins",
                    "channel": "Check-in reminders",
                    "importance": "low",
                    "timeout": 60,
                    "notification_icon": "mdi:check",
                    **({"clickAction": self.panel_path} if self.panel_path else {}),
                    "actions": [{"action": f"{ACTION_PREFIX}UNDO_{r['id']}", "title": "Undo"}],
                },
            })

    def _undo_checkin(self, conn, r, now: datetime, out: Outbox) -> None:
        ck = conn.execute("SELECT * FROM checkins WHERE reminder_id = ?", (r["id"],)).fetchone()
        if not ck or ck["status"] not in ("done", "skipped") or ck["resolved_by"] != "notification":
            return
        if ck["entry_id"]:
            conn.execute("DELETE FROM entries WHERE id = ?", (ck["entry_id"],))
        conn.execute(
            "UPDATE checkins SET status = 'due', entry_id = NULL, resolved_at = NULL, resolved_by = NULL WHERE id = ?",
            (ck["id"],),
        )
        conn.execute(
            "UPDATE reminders SET status = 'active', next_at = ?, answered_at = NULL, updated_at = ? WHERE id = ?",
            (iso(now), iso(now), r["id"]),
        )
        out.add("event", r["user_id"], r["id"], "undone", [{"name": "Check-in", "time": ck["local_time"]}], "checkin")

    def water_status(self, user_id: str) -> dict | None:
        """Today's water against the goal, for the dashboard card and Home Assistant (None without a water tracker)."""
        with self.db.connect() as conn:
            h = self._person_for(conn, user_id)["hydration"]
            tracker = self._water_tracker(conn, user_id, h)
            if not tracker:
                return None
            day = self.clock().astimezone(self.tz).date().isoformat()
            return {"tracker_id": tracker["id"], "name": tracker["name"], "unit": tracker["config"].get("unit", ""),
                    "goal": tracker["config"].get("goal"), "today": self._water_total(conn, tracker, day),
                    "step": h["amount"] if tracker["config"]["mode"] == "amount" else 1}

    async def log_water(self, user_id: str, add: float) -> None:
        """Water logged from Home Assistant (a dashboard or another app): it answers a water reminder that's
        waiting, the same as its +1 button, or else adds to today's total."""
        rid = None
        with self.db.connect() as conn:
            r = conn.execute("SELECT id FROM reminders WHERE user_id = ? AND kind = 'hydration' AND status IN ('active', 'snoozed') "
                             "ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
            rid = r["id"] if r else None
        if rid:
            await self.answer_reminder(rid, f"WATER_{add:g}", source="homeassistant")
            return
        async with self.lock:
            now = self.clock()
            with self.db.connect() as conn:
                tracker = self._water_tracker(conn, user_id, self._person_for(conn, user_id)["hydration"])
                if not tracker:
                    raise NotFound("No water tracker")
                local = now.astimezone(self.tz)
                day = local.date().isoformat()
                existing = conn.execute("SELECT id FROM entries WHERE tracker_id = ? AND day = ?", (tracker["id"], day)).fetchone() \
                    if tracker["frequency"] == "daily" else None
                if existing:
                    conn.execute("UPDATE entries SET value_num = value_num + ?, logged_at = ?, updated_at = ? WHERE id = ?",
                                 (add, local.isoformat(timespec="seconds"), iso(now), existing["id"]))
                else:
                    conn.execute("INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, source, created_at, updated_at) "
                                 "VALUES (?, ?, ?, ?, ?, 'homeassistant', ?, ?)",
                                 (user_id, tracker["id"], day, local.isoformat(timespec="seconds"), add, iso(now), iso(now)))

    async def checkin_logged(self, user_id: str) -> None:
        """Something was saved on the Check-in screen: that answers any check-in reminder waiting."""
        async with self.lock:
            now = self.clock()
            out = Outbox()
            with self.db.connect() as conn:
                for ck in conn.execute(
                    "SELECT * FROM checkins WHERE user_id = ? AND status = 'due'", (user_id,)
                ).fetchall():
                    self._end_checkin(conn, ck, "done", now, "app", out)
            await self._flush(out)

    def next_checkin(self, user_id: str) -> str | None:
        """Local time of the next check-in reminder today, for the app."""
        now = self.clock()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT local_time FROM checkins WHERE user_id = ? AND status = 'scheduled' AND local_day = ? "
                "ORDER BY due_at LIMIT 1",
                (user_id, self._local_today(now).isoformat()),
            ).fetchone()
        return row["local_time"] if row else None

    # ================= water reminders =================

    def _water_tracker(self, conn, user_id: str, h: dict):
        if h["tracker_id"]:
            row = conn.execute(
                "SELECT * FROM trackers WHERE id = ? AND user_id = ? AND hidden = 0", (h["tracker_id"], user_id)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM trackers WHERE user_id = ? AND key = 'water' AND hidden = 0", (user_id,)
            ).fetchone()
        if not row or row["kind"] != "factor":
            return None
        t = dict(row, config=json.loads(row["config"]))
        return t if t["config"].get("mode") in ("count", "amount") else None

    @staticmethod
    def _water_total(conn, tracker: dict, day: str) -> float:
        total = conn.execute(
            "SELECT COALESCE(SUM(value_num), 0) FROM entries WHERE tracker_id = ? AND day = ?", (tracker["id"], day)
        ).fetchone()[0]
        return int(total) if total == int(total) else total

    def _hydration(self, conn, now: datetime, out: Outbox) -> None:
        local = now.astimezone(self.tz)
        today = local.date()
        hhmm = local.strftime("%H:%M")
        for row in conn.execute("SELECT user_id, settings FROM person_settings").fetchall():
            user_id = row["user_id"]
            h = person_settings(json.loads(row["settings"]))["hydration"]
            active = conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? AND kind = 'hydration' AND status IN ('active', 'snoozed') "
                "ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            tracker = self._water_tracker(conn, user_id, h) if h["enabled"] else None
            in_window = bool(tracker) and runs_on(h, today) and h["start"] <= hhmm < h["end"]
            goal = tracker["config"].get("goal") if tracker else None
            total = self._water_total(conn, tracker, today.isoformat()) if tracker else 0
            if not in_window or (goal and total >= goal):
                if active:
                    self._close(conn, active, now, out)
                continue
            last_drink = conn.execute(
                "SELECT MAX(updated_at) FROM entries WHERE tracker_id = ? AND day = ?",
                (tracker["id"], today.isoformat()),
            ).fetchone()[0]
            if active:
                if last_drink and last_drink > active["created_at"]:
                    self._close(conn, active, now, out)  # had a drink since: no need to ask
                continue
            h_, m_ = map(int, h["start"].split(":"))
            window_start = iso(datetime.combine(today, time(h_, m_), self.tz))
            last_reminder = conn.execute(
                "SELECT MAX(created_at) FROM reminders WHERE user_id = ? AND kind = 'hydration'", (user_id,)
            ).fetchone()[0]
            since = max(window_start, last_drink or "", last_reminder or "")
            if parse(since) + timedelta(minutes=h["every"]) <= now:
                conn.execute(
                    "INSERT INTO reminders (user_id, kind, due_at, status, next_at, created_at, updated_at) "
                    "VALUES (?, 'hydration', ?, 'active', ?, ?, ?)",
                    (user_id, iso(now), iso(now), iso(now), iso(now)),
                )

    # ================= three good things =================

    GOOD_THING_WINDOW = timedelta(minutes=90)  # a prompt is only sent this long after its time

    @staticmethod
    def good_thing_prompt(hhmm: str) -> str:
        if hhmm < "14:00":
            return "What's gone well so far today?"
        if hhmm < "18:00":
            return "What's one good thing from this afternoon?"
        return "Before bed: what's one good thing from today?"

    def _good_things(self, conn, now: datetime, out: Outbox) -> None:
        """A gentle prompt at each of the day's times, if asked for and not already written."""
        local = now.astimezone(self.tz)
        today = local.date().isoformat()
        hhmm = local.strftime("%H:%M")
        rows = conn.execute("SELECT * FROM trackers WHERE kind = 'gratitude' AND hidden = 0").fetchall()
        for t in rows:
            cfg = json.loads(t["config"] or "{}")
            times = cfg.get("times") or []
            slot = max((i for i, x in enumerate(times) if x <= hhmm), default=None)
            written = {r[0] for r in conn.execute(
                "SELECT value_num FROM entries WHERE tracker_id = ? AND day = ?", (t["id"], today)).fetchall()}
            for r in conn.execute("SELECT * FROM reminders WHERE user_id = ? AND kind = 'gratitude' "
                                  "AND status IN ('active', 'snoozed')", (t["user_id"],)).fetchall():
                p = json.loads(r["payload"] or "{}")
                if p.get("day") != today or p.get("slot") != slot or p.get("slot") in written or not cfg.get("remind"):
                    self._close(conn, r, now, out)
            if not cfg.get("remind") or slot is None or slot in written:
                continue
            h, m = map(int, times[slot].split(":"))
            if now - datetime.combine(local.date(), time(h, m), self.tz) > self.GOOD_THING_WINDOW:
                continue
            asked = any(json.loads(r["payload"] or "{}").get("slot") == slot for r in conn.execute(
                "SELECT payload FROM reminders WHERE user_id = ? AND kind = 'gratitude' AND created_at >= ?",
                (t["user_id"], iso(now - timedelta(hours=20)))).fetchall()
                if json.loads(r["payload"] or "{}").get("day") == today)
            if asked:
                continue
            conn.execute(
                "INSERT INTO reminders (user_id, kind, due_at, status, next_at, created_at, updated_at, payload) "
                "VALUES (?, 'gratitude', ?, 'active', ?, ?, ?, ?)",
                (t["user_id"], iso(now), iso(now), iso(now), iso(now),
                 json.dumps({"tracker_id": t["id"], "slot": slot, "day": today, "time": times[slot]})))

    def _send_good_thing(self, conn, r, now: datetime, out: Outbox) -> None:
        p = json.loads(r["payload"] or "{}")
        rid = r["id"]
        data = {
            "tag": self._tag(rid),
            "group": "wellbeing-reflect",
            "channel": "Good things",
            "importance": "low",
            "notification_icon": "mdi:sprout",
            "color": "#2c5d86",
            "actions": [
                {"action": f"{ACTION_PREFIX}GOOD_{rid}", "title": "Write it", "behavior": "textInput",
                 "textInputButtonTitle": "Save", "textInputPlaceholder": "One good thing"},
                {"action": f"{ACTION_PREFIX}SKIP_{rid}", "title": "Not now"},
            ],
        }
        if self.panel_path:
            data["clickAction"] = self.panel_path
        out.add("notify", r["user_id"], {"title": "One good thing", "message": self.good_thing_prompt(p.get("time", "12:00")),
                                         "data": data})
        out.add("event", r["user_id"], rid, "sent", [], "gratitude")
        conn.execute("UPDATE reminders SET sends = sends + 1, status = 'active', next_at = NULL, updated_at = ? WHERE id = ?",
                     (iso(now), rid))

    def _answer_good_thing(self, conn, r, verb: str, reply: str | None, now: datetime, out: Outbox) -> None:
        p = json.loads(r["payload"] or "{}")
        text = (reply or "").strip()[:280]
        if verb == "GOOD" and text:
            local = now.astimezone(self.tz)
            cur = conn.execute(
                "INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, note, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'notification', ?, ?)",
                (r["user_id"], p.get("tracker_id"), p.get("day") or local.date().isoformat(),
                 local.isoformat(timespec="seconds"), p.get("slot"), text, iso(now), iso(now)))
            conn.execute("UPDATE reminders SET answered_at = ?, payload = ? WHERE id = ?",
                         (iso(now), json.dumps({**p, "entry_id": cur.lastrowid}), r["id"]))
            out.add("event", r["user_id"], r["id"], "logged", [], "gratitude")
        elif verb != "SKIP":
            return
        self._close(conn, r, now, out)

    @staticmethod
    def _unit_for(n, unit: str) -> str:
        if not unit:
            return ""
        if n == 1:
            if unit.endswith("sses"):
                return unit[:-2]
            if unit.endswith("s") and len(unit) > 3:
                return unit[:-1]
        return unit

    def _water_steps(self, tracker: dict, h: dict) -> list[tuple[float, str]]:
        unit = tracker["config"].get("unit", "")
        if tracker["config"]["mode"] == "amount":
            a = h["amount"]
            return [(a, f"+{a} {unit}".strip()), (a * 2, f"+{a * 2} {unit}".strip())]
        return [(1, f"+1 {self._unit_for(1, unit)}".strip()), (2, f"+2 {unit}".strip())]

    def _send_hydration(self, conn, r, now: datetime, out: Outbox) -> None:
        person = self._person_for(conn, r["user_id"])
        h = person["hydration"]
        tracker = self._water_tracker(conn, r["user_id"], h)
        if not tracker:
            self._close(conn, r, now, out)
            return
        rid = r["id"]
        local_day = now.astimezone(self.tz).date().isoformat()
        total = self._water_total(conn, tracker, local_day)
        unit = tracker["config"].get("unit", "")
        goal = tracker["config"].get("goal")
        so_far = f"{total} of {goal} {unit}" if goal else f"{total} {unit}"
        data = {
            "tag": self._tag(rid),
            "group": "wellbeing-water",
            "channel": "Water reminders",
            "importance": "default",
            "notification_icon": "mdi:cup-water",
            "color": "#2c5d86",
            "actions": [{"action": f"{ACTION_PREFIX}WATER_{v}_{rid}", "title": label}
                        for v, label in self._water_steps(tracker, h)]
                       + [{"action": f"{ACTION_PREFIX}SNOOZE_{rid}", "title": f"Snooze {person['snooze_minutes']} min"}],
        }
        if self.panel_path:
            data["clickAction"] = self.panel_path
        out.add("notify", r["user_id"], {
            "title": "Time for some water",
            "message": f"{so_far.strip()} so far today. Tap how much you've just had.",
            "data": data,
        })
        out.add("event", r["user_id"], rid, "sent", [], "hydration")
        conn.execute(
            "UPDATE reminders SET sends = sends + 1, status = 'active', next_at = NULL, updated_at = ? WHERE id = ?",
            (iso(now), rid),
        )

    def _answer_hydration(self, conn, r, verb: str, now: datetime, out: Outbox) -> None:
        person = self._person_for(conn, r["user_id"])
        if verb == "SNOOZE":
            until = now + timedelta(minutes=person["snooze_minutes"])
            conn.execute(
                "UPDATE reminders SET status = 'snoozed', next_at = ?, updated_at = ? WHERE id = ?",
                (iso(until), iso(now), r["id"]),
            )
            out.add("clear", r["user_id"], self._tag(r["id"]))
            out.add("event", r["user_id"], r["id"], "snoozed", [], "hydration")
            return
        if not verb.startswith("WATER_"):
            return
        tracker = self._water_tracker(conn, r["user_id"], person["hydration"])
        try:
            add = float(verb[len("WATER_"):])
        except ValueError:
            return
        if not tracker or not 0 < add <= 5000:
            return
        add = int(add) if add == int(add) else add
        local = now.astimezone(self.tz)
        day = local.date().isoformat()
        existing = None
        if tracker["frequency"] == "daily":
            existing = conn.execute(
                "SELECT id, value_num FROM entries WHERE tracker_id = ? AND day = ?", (tracker["id"], day)
            ).fetchone()
        if existing:
            conn.execute(
                "UPDATE entries SET value_num = value_num + ?, logged_at = ?, updated_at = ? WHERE id = ?",
                (add, local.isoformat(timespec="seconds"), iso(now), existing["id"]),
            )
            payload = {"entry_id": existing["id"], "before": existing["value_num"], "added": add}
        else:
            cur = conn.execute(
                "INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'notification', ?, ?)",
                (r["user_id"], tracker["id"], day, local.isoformat(timespec="seconds"), add, iso(now), iso(now)),
            )
            payload = {"entry_id": cur.lastrowid, "before": None, "added": add}
        conn.execute("UPDATE reminders SET answered_at = ?, payload = ? WHERE id = ?",
                     (iso(now), json.dumps(payload), r["id"]))
        self._close(conn, r, now, out)
        out.add("event", r["user_id"], r["id"], "logged", [], "hydration")
        if person["undo"]:
            unit = tracker["config"].get("unit", "")
            total = self._water_total(conn, tracker, day)
            goal = tracker["config"].get("goal")
            out.add("notify", r["user_id"], {
                "title": f"Logged {add} {self._unit_for(add, unit)}".strip(),
                "message": (f"{total} of {goal} {unit} today." if goal else f"{total} {unit} today.") + " Tap Undo if that was a mistake.",
                "data": {
                    "tag": f"wbt-undo-{r['id']}",
                    "group": "wellbeing-water",
                    "channel": "Water reminders",
                    "importance": "low",
                    "timeout": 60,
                    "notification_icon": "mdi:check",
                    "actions": [{"action": f"{ACTION_PREFIX}UNDO_{r['id']}", "title": "Undo"}],
                },
            })

    def _undo_hydration(self, conn, r, now: datetime, out: Outbox) -> None:
        if not r["payload"]:
            return
        p = json.loads(r["payload"])
        if p.get("before") is None:
            conn.execute("DELETE FROM entries WHERE id = ?", (p["entry_id"],))
        else:
            conn.execute("UPDATE entries SET value_num = ?, updated_at = ? WHERE id = ?",
                         (p["before"], iso(now), p["entry_id"]))
        conn.execute("UPDATE reminders SET payload = NULL, answered_at = NULL WHERE id = ?", (r["id"],))
        out.add("event", r["user_id"], r["id"], "undone", [], "hydration")

    # ================= editing logged doses =================

    async def entry_changed(self, user_id: str, entry_id: int) -> None:
        """A logged dose's time changed: reminders timed from it are worked out again."""
        async with self.lock:
            with self.db.connect() as conn:
                conn.execute(
                    "DELETE FROM doses WHERE user_id = ? AND anchor_entry_id = ? AND status = 'scheduled'",
                    (user_id, entry_id),
                )
        await self.tick()

    # ================= Home Assistant side effects =================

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


    # ================= supply and refills =================

    def _supply_settings(self, conn, tracker_id: int) -> dict:
        row = conn.execute("SELECT settings FROM supplies WHERE tracker_id = ?", (tracker_id,)).fetchone()
        return supply_settings(json.loads(row["settings"]) if row else None)

    def _per_day_guess(self, conn, tracker_id: int, cfg: dict, now: datetime) -> tuple[float | None, str | None]:
        """How many a day: from the reminder times and amounts, or else from what was logged lately."""
        usual = float(cfg.get("quantity") or 1)
        row = conn.execute("SELECT enabled, settings FROM schedules WHERE tracker_id = ?", (tracker_id,)).fetchone()
        if row and row["enabled"]:
            s = schedule_settings(json.loads(row["settings"]))
            if s["mode"] == "times" and s["times"]:
                per_day = sum(float(amount_at(s, t) or usual) for t in s["times"])
                d = s["days"]
                if d["mode"] == "weekdays":
                    per_day *= len(d["weekdays"]) / 7
                elif d["mode"] == "interval":
                    per_day /= d["every"]
                return round(per_day, 2), "reminders"
        today = self._local_today(now)
        since = (today - timedelta(days=14)).isoformat()
        rows = conn.execute(
            "SELECT day, value_num FROM entries WHERE tracker_id = ? AND day >= ? AND day < ?",
            (tracker_id, since, today.isoformat()),
        ).fetchall()
        if rows and min(r["day"] for r in rows) <= (today - timedelta(days=7)).isoformat():
            return round(sum(float(r["value_num"] or 0) for r in rows) / 14, 2), "logged"
        return None, None

    def _used_since(self, conn, tracker_id: int, count_at: str | None) -> float:
        if not count_at:
            return 0.0
        start = parse(count_at)
        rows = conn.execute(
            "SELECT logged_at, value_num FROM entries WHERE tracker_id = ? AND day >= ?",
            (tracker_id, (start.astimezone(self.tz).date() - timedelta(days=1)).isoformat()),
        ).fetchall()
        # Logged times are to the second, so compare to the second: a dose logged in the same
        # second as the count was taken still comes off.
        start = start.replace(microsecond=0)
        return sum(float(r["value_num"] or 0) for r in rows if parse(r["logged_at"]) >= start)

    def _supply_view(self, conn, tracker: dict, now: datetime) -> dict:
        s = self._supply_settings(conn, tracker["id"])
        cfg = tracker["config"]
        guess = self._per_day_guess(conn, tracker["id"], cfg, now)
        view = {"tracker_id": tracker["id"], "settings": s, "guess": {"per_day": guess[0], "source": guess[1]}}
        if s["enabled"]:
            today = self._local_today(now)
            view["status"] = supply_status(s, self._used_since(conn, tracker["id"], s["count_at"]), guess,
                                           cfg.get("counted_as") or "dose", today)
            view["supplies"] = self._by_script(conn, tracker["id"], s, view["status"]["per_day"], today)
            view["status"]["script"] = view["supplies"][0] if view["supplies"] and view["supplies"][0]["current"] else None
        return view

    def _by_script(self, conn, tracker_id: int, s: dict, per_day, today: date) -> list[dict]:
        """Each supply as the doctor sees it, newest first: when it should run out, and how many
        weren't logged against it. Doses on the supply date count towards it; today's don't yet."""
        out = []
        for p in supply_periods(s):
            end = min(date.fromisoformat(p["until"]), today) if p["until"] else today
            row = conn.execute(
                "SELECT COALESCE(SUM(value_num), 0) AS n FROM entries WHERE tracker_id = ? AND day >= ? AND day < ?",
                (tracker_id, p["day"], end.isoformat()),
            ).fetchone()
            view = by_script(p, per_day, float(row["n"] or 0), today)
            if view:
                out.append(view)
        return out[::-1]

    def get_supply(self, user_id: str, tracker_id: int) -> dict:
        tracker = self.db.get_tracker(user_id, tracker_id)
        if tracker["kind"] != "medication":
            raise ValidationError("Supply is for medications")
        with self.db.connect() as conn:
            return self._supply_view(conn, tracker, self.clock())

    def supply_overview(self, user_id: str) -> list[dict]:
        """Every medication that's tracking its supply, with what's left and any warnings."""
        out = []
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT t.* FROM trackers t JOIN supplies s ON s.tracker_id = t.id WHERE t.user_id = ?", (user_id,)
            ).fetchall()
            for r in rows:
                tracker = {**dict(r), "config": json.loads(r["config"] or "{}")}
                view = self._supply_view(conn, tracker, self.clock())
                if view["settings"]["enabled"]:
                    out.append(view)
        return out

    def save_supply(self, user_id: str, tracker_id: int, data: dict) -> dict:
        tracker = self.db.get_tracker(user_id, tracker_id)
        if tracker["kind"] != "medication":
            raise ValidationError("Supply is for medications")
        now = self.clock()
        with self.db.connect() as conn:
            current = self._supply_settings(conn, tracker_id)
            merged = {**current, **data}
            if "count" in data and not data.get("count_at"):
                merged["count_at"] = iso(now)  # "how many do you have now?" means now
            if (current["last_refill"] and merged.get("last_refill") and merged["last_refill"] > current["last_refill"]):
                # a later supply date is a new supply: the one before goes into the history
                merged = record_supply(merged, current["last_refill"], current["supplied"] or current["pack"])
            clean = normalise_supply(merged)
            conn.execute(
                "INSERT INTO supplies (tracker_id, user_id, settings, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(tracker_id) DO UPDATE SET settings = excluded.settings, updated_at = excluded.updated_at",
                (tracker_id, user_id, json.dumps(clean), iso(now)),
            )
            return self._supply_view(conn, tracker, now)

    def refill(self, user_id: str, tracker_id: int, data: dict) -> dict:
        """Add a refill: tops up what's left, starts the early-supply wait, and uses a repeat."""
        tracker = self.db.get_tracker(user_id, tracker_id)
        now = self.clock()
        with self.db.connect() as conn:
            s = self._supply_settings(conn, tracker_id)
            if not s["enabled"]:
                raise ValidationError("Turn on supply tracking first")
            try:
                quantity = float(data.get("quantity"))
            except (TypeError, ValueError):
                raise ValidationError("How many did you get?") from None
            if not 0 < quantity <= 10000:
                raise ValidationError("How many did you get?")
            day = data.get("day") or self._local_today(now).isoformat()
            stock = max(0.0, float(s["count"] or 0) - self._used_since(conn, tracker_id, s["count_at"]))
            new = {**s, "count": stock + quantity, "count_at": iso(now), "last_refill": day, "supplied": quantity}
            if s["last_refill"] and s["last_refill"] != day:
                new = record_supply(new, s["last_refill"], s["supplied"] or s["pack"])
            script = data.get("new_script")
            if isinstance(script, dict):
                new["repeats"] = script.get("repeats")
                new["expires"] = script.get("expires") or s["expires"]
                # a new script: written on the day given (or the supply date), with these repeats
                new["prescribed"] = script.get("prescribed") or day
                new["script_repeats"] = script.get("repeats")
            elif data.get("used_repeat") and s["repeats"] is not None:
                if s["repeats"] <= 0:
                    raise ValidationError("There are no repeats left. Add the new script instead")
                new["repeats"] = s["repeats"] - 1
            if not s["pack"]:
                new["pack"] = quantity
            clean = normalise_supply(new)
            conn.execute("UPDATE supplies SET settings = ?, updated_at = ? WHERE tracker_id = ?",
                         (json.dumps(clean), iso(now), tracker_id))
            conn.execute("DELETE FROM supply_alerts WHERE tracker_id = ? AND kind IN ('out', 'low')", (tracker_id,))
            if isinstance(script, dict):
                conn.execute("DELETE FROM supply_alerts WHERE tracker_id = ?", (tracker_id,))
            return {**self._supply_view(conn, tracker, now), "previous": s}

    SUPPLY_TITLES = {
        "out": "You're out of {name}",
        "low": "{name} is running low",
        "script": "Book a doctor's visit for {name}",
    }

    def _supply_alerts(self, conn, now: datetime, out: Outbox) -> None:
        """Send each supply warning once, in the daytime, and again only after it has cleared."""
        local = now.astimezone(self.tz)
        if not "09:00" <= local.strftime("%H:%M") < "20:00":
            return
        rows = conn.execute(
            "SELECT t.*, s.settings AS supply FROM trackers t JOIN supplies s ON s.tracker_id = t.id "
            "WHERE t.hidden = 0"
        ).fetchall()
        for r in rows:
            if not json.loads(r["supply"]).get("enabled"):
                continue
            tracker = {**dict(r), "config": json.loads(r["config"] or "{}")}
            st = self._supply_view(conn, tracker, now)["status"]
            active = {a["kind"]: a for a in st["alerts"]}
            sent = {x["kind"] for x in conn.execute("SELECT kind FROM supply_alerts WHERE tracker_id = ?", (r["id"],))}
            for kind in sent - set(active):
                conn.execute("DELETE FROM supply_alerts WHERE tracker_id = ? AND kind = ?", (r["id"], kind))
            for kind, alert in active.items():
                if kind in sent:
                    continue
                conn.execute("INSERT INTO supply_alerts (tracker_id, kind, sent_at) VALUES (?, ?, ?)",
                             (r["id"], kind, iso(now)))
                left = f"{st['stock']:g} {st['word']} left" + (
                    f", about {st['days_left']} days" if st["days_left"] is not None and kind != "low" else "")
                message = alert["text"] + "." if kind == "low" else f"{alert['text']}. {left}."
                data = {"tag": f"wbt-supply-{r['id']}-{kind}", "group": "wellbeing-supply",
                        "channel": "Medication supply", "importance": "default", "notification_icon": "mdi:pill",
                        "color": "#2c5d86"}
                if self.panel_path:
                    data["clickAction"] = self.panel_path
                out.add("notify", r["user_id"], {"title": self.SUPPLY_TITLES[kind].format(name=r["name"]),
                                                 "message": message, "data": data})
                out.add("event", r["user_id"], None, kind, [{"name": r["name"], "time": None}], "supply")


    TODO_TITLES = {
        "refill": "Refill {name}",
        "script": "See your doctor for a new {name} script",
    }

    @staticmethod
    def open_line() -> str:
        """The last line of each to-do item: where to open Wellbeing in Home Assistant (apps that show
        the list, Stimworld for one, turn it into a link)."""
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return ""  # not running as a Home Assistant app
        import socket
        host = os.environ.get("HOSTNAME") or socket.gethostname() or ""  # the app's hostname is its slug, with dashes
        slug = host.replace("-", "_") if "-" in host else ""
        return f"\n\nOpen in Wellbeing: /hassio/ingress/{slug}" if slug else ""

    GRACE = timedelta(minutes=2)  # a just-added item may not be on the list yet when it's read

    def _supply_todos(self, conn, now: datetime, out: Outbox, seen: dict[str, list[dict]] | None = None) -> None:
        """Keep refills and new scripts on the person's to-do list: added when a warning starts,
        moved when its date changes, ticked off when it clears (a refill logged, a new script).
        One taken off the list by hand stays off until the warning clears or changes."""
        seen = seen or {}
        today = self._local_today(now)
        lists = {r["user_id"]: person_settings(json.loads(r["settings"])).get("todo_list")
                 for r in conn.execute("SELECT user_id, settings FROM person_settings")}
        rows = conn.execute(
            "SELECT t.*, s.settings AS supply FROM trackers t JOIN supplies s ON s.tracker_id = t.id"
        ).fetchall()
        wanted: dict[tuple[int, str], dict] = {}
        for r in rows:
            todo_list = lists.get(r["user_id"])
            if not todo_list or r["hidden"] or not json.loads(r["supply"]).get("enabled"):
                continue
            tracker = {**dict(r), "config": json.loads(r["config"] or "{}")}
            st = self._supply_view(conn, tracker, now)["status"]
            kinds = {a["kind"] for a in st["alerts"]}
            left = f"{st['stock']:g} {st['word']} left" + (f", runs out {st['runs_out_text']}" if st["runs_out_text"] else "")
            if kinds & {"low", "out"}:
                due = st["refill_from"] or (today.isoformat() if "out" in kinds else st["runs_out"])
                wanted[(r["id"], "refill")] = {"list": todo_list, "user_id": r["user_id"], "due": due,
                                               "summary": self.TODO_TITLES["refill"].format(name=r["name"]),
                                               "description": f"{left}. From Wellbeing.{self.open_line()}"}
            if "script" in kinds:
                due = max(st["script_by"], today.isoformat()) if st["script_by"] else today.isoformat()
                wanted[(r["id"], "script")] = {"list": todo_list, "user_id": r["user_id"], "due": due,
                                               "summary": self.TODO_TITLES["script"].format(name=r["name"]),
                                               "description": f"New script needed by {st['script_by_text'] or 'now'}. {left}. From Wellbeing.{self.open_line()}"}
        have = {(x["tracker_id"], x["kind"]): dict(x) for x in conn.execute("SELECT * FROM supply_todos")}
        for key, was in have.items():
            items = seen.get(was["todo_list"])
            if (not was["dismissed"] and items is not None and now - parse(was["added_at"]) >= self.GRACE
                    and not any(i.get("summary") == was["summary"] for i in items)):
                # taken off the list by hand (closed in Stimworld, say): leave it off for now
                conn.execute("UPDATE supply_todos SET dismissed = 1 WHERE tracker_id = ? AND kind = ?", key)
                was["dismissed"] = 1
            if key not in wanted or wanted[key]["list"] != was["todo_list"]:
                # dealt with (or the list changed): tick it off where it was
                if not was["dismissed"]:
                    out.add("todo", was["todo_list"], "update_item", {"item": was["summary"], "status": "completed"})
                conn.execute("DELETE FROM supply_todos WHERE tracker_id = ? AND kind = ?", key)
        for key, w in wanted.items():
            was = have.get(key)
            if was and was["todo_list"] == w["list"]:
                if was["dismissed"]:
                    continue
                if (w["due"] or None) != (was["due"] or None) or w["description"] != was.get("description"):
                    out.add("todo", w["list"], "update_item", {"item": was["summary"], "due_date": w["due"],
                                                               "description": w["description"]})
                    conn.execute("UPDATE supply_todos SET due = ?, description = ? WHERE tracker_id = ? AND kind = ?",
                                 (w["due"], w["description"], *key))
                continue
            out.add("todo", w["list"], "add_item", {"item": w["summary"], "due_date": w["due"],
                                                    "description": w["description"]})
            conn.execute("INSERT OR REPLACE INTO supply_todos (tracker_id, kind, todo_list, summary, due, added_at, description) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (*key, w["list"], w["summary"], w["due"], iso(now), w["description"]))

    # ----- doses on the to-do list -----

    async def _read_dose_lists(self) -> dict[str, list[dict]]:
        """The to-do lists that have doses on them, as they stand now (to see which were ticked off)."""
        if not hasattr(self.ha, "get_todo_items"):
            return {}
        with self.db.connect() as conn:
            lists = [r[0] for r in conn.execute(
                "SELECT todo_list FROM dose_todos UNION SELECT todo_list FROM supply_todos")]
        seen = {}
        for entity in lists:
            try:
                items = await self.ha.get_todo_items(entity)
            except Exception:
                log.exception("Reading %s failed", entity)
                items = None
            if items is not None:
                seen[entity] = items
        return seen

    def _dose_todos(self, conn, now: datetime, out: Outbox, seen: dict[str, list[dict]]) -> None:
        """Medication doses that are due go on the person's to-do list as "Take X (8am)", due at that
        time. Ticking one off there (or in Stimworld, which shows the list) logs it as taken. Answering
        it here ticks it off the list (taken) or takes it off (skipped, missed)."""
        rows = {r["dose_id"]: dict(r) for r in conn.execute("SELECT * FROM dose_todos")}
        gone: set[int] = set()
        # what the list says: learn each item's id, and log the ones ticked off
        for dose_id, row in rows.items():
            items = seen.get(row["todo_list"])
            if items is None:
                continue
            if not row["uid"]:
                claimed = {r["uid"] for r in rows.values() if r["uid"]}
                match = next((i for i in items if i.get("summary") == row["summary"] and i.get("status") == "needs_action"
                              and i.get("uid") and i["uid"] not in claimed), None)
                if match:
                    row["uid"] = match["uid"]
                    conn.execute("UPDATE dose_todos SET uid = ? WHERE dose_id = ?", (match["uid"], dose_id))
                continue
            item = next((i for i in items if i.get("uid") == row["uid"]), None)
            if item is None:
                # taken off the list (closed in Stimworld, say): skipped, not taken
                dose = conn.execute("SELECT * FROM doses WHERE id = ?", (dose_id,)).fetchone()
                if dose and dose["status"] in ("due", "scheduled"):
                    info = self._resolve(conn, dose, "skipped", now, "todo", None, out)
                    out.add("event", dose["user_id"], dose["reminder_id"], "skipped", [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
                conn.execute("DELETE FROM dose_todos WHERE dose_id = ?", (dose_id,))
                gone.add(dose_id)
                continue
            if item and item.get("status") == "completed":
                dose = conn.execute("SELECT * FROM doses WHERE id = ?", (dose_id,)).fetchone()
                if dose and dose["status"] in ("due", "scheduled"):
                    info = self._resolve(conn, dose, "taken", now, "todo", None, out)
                    out.add("event", dose["user_id"], dose["reminder_id"], "taken", [info])
                    self._rerender(conn, dose["reminder_id"], now, out)
        # what should be on it
        lists = {}
        for r in conn.execute("SELECT user_id, settings FROM person_settings"):
            p = person_settings(json.loads(r["settings"]))
            if p.get("todo_list") and p.get("todo_doses"):
                lists[r["user_id"]] = p["todo_list"]
        wanted: dict[int, dict] = {}
        for d in conn.execute(
            "SELECT d.* FROM doses d JOIN trackers t ON t.id = d.tracker_id "
            "WHERE d.status = 'due' AND t.kind = 'medication' AND t.hidden = 0"
        ).fetchall():
            todo_list = lists.get(d["user_id"])
            if not todo_list:
                continue
            info = self._dose_info(conn, d)
            due = parse(d["due_at"]).astimezone(self.tz)
            notes = " ".join(x for x in (info["amount"] and f"{info['amount']}.", info["notes"]) if x)
            wanted[d["id"]] = {"list": todo_list, "summary": f"Take {info['name']} ({describe_time(d['local_time'])})",
                               "due": due.strftime("%Y-%m-%d %H:%M:%S"),
                               "description": f"{notes + ' ' if notes else ''}From Wellbeing. Tick it off to log it as taken, "
                                              f"or close it to skip it.{self.open_line()}"}
        for dose_id in gone:
            rows.pop(dose_id, None)
        for dose_id, row in rows.items():
            w = wanted.get(dose_id)
            if w and w["list"] == row["todo_list"]:
                continue
            dose = conn.execute("SELECT status FROM doses WHERE id = ?", (dose_id,)).fetchone()
            item = row["uid"] or row["summary"]
            if dose and dose["status"] == "taken":
                out.add("todo", row["todo_list"], "update_item", {"item": item, "status": "completed"})
            else:  # skipped, missed, or the list changed: not something done, so off the list
                out.add("todo", row["todo_list"], "remove_item", {"item": item})
            conn.execute("DELETE FROM dose_todos WHERE dose_id = ?", (dose_id,))
        for dose_id, w in wanted.items():
            if dose_id in rows and rows[dose_id]["todo_list"] == w["list"]:
                continue
            out.add("todo", w["list"], "add_item", {"item": w["summary"], "due_datetime": w["due"],
                                                    "description": w["description"]})
            conn.execute("INSERT OR REPLACE INTO dose_todos (dose_id, todo_list, summary, uid, added_at) "
                         "VALUES (?, ?, ?, NULL, ?)", (dose_id, w["list"], w["summary"], iso(now)))

    # ================= nights of sleep =================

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

    # Which night counts for a morning: yours, then Sleep as Android, then Home Assistant's Awake
    # switch, then the estimate from your home, then Android's.
    SLEEP_PRIORITY = {"you": 0, "removed": 0, "sleep_as_android": 1, "awake_switch": 2, "home": 3, "android": 4}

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

    # ================= good news =================

    def encouragement(self, user_id: str) -> dict:
        """Improvements worth mentioning, and the last seven days in a few facts."""
        today = self._local_today(self.clock())
        trackers = self.db.list_trackers(user_id, include_hidden=False)
        entries = self.db.list_entries(user_id, (today - timedelta(days=65)).isoformat(), today.isoformat())
        sleep_t = next((t for t in trackers if t["kind"] == "sleep"), None)
        goal = float((sleep_t or {}).get("config", {}).get("goal") or 8)
        with self.db.connect() as conn:
            doses = [dict(r) for r in conn.execute(
                "SELECT status FROM doses WHERE user_id = ? AND local_day > ? AND local_day <= ?",
                (user_id, (today - timedelta(days=7)).isoformat(), today.isoformat())).fetchall()]
        return {"highlights": encourage.highlights(trackers, entries, today, goal),
                "week": encourage.week_recap(trackers, entries, doses, today, goal)}

    # ================= notifications inside the app =================

    def _preview(self, rid: int, now: datetime) -> dict | None:
        """The notification a reminder would send right now, without sending it or changing anything."""
        out = Outbox()
        try:
            with self.db.connect() as conn:
                self._send_one(conn, rid, now, out)
                raise _DryRun
        except _DryRun:
            pass
        return next((c[2] for c in out.calls if c[0] == "notify"), None)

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

    # ================= filled in from Home Assistant =================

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


class _DryRun(Exception):
    pass


def day_values(points: list[dict], how: str, tz, start: datetime) -> dict:
    """{local day: (value, time of the last reading)} from Home Assistant history.

    latest: the last reading of the day (weight, last night's sleep)
    highest: the highest that day (daily totals that reset at midnight, like steps)
    average: the mean of the day's readings (heart rate)
    """
    by_day: dict = {}
    for p in points:
        try:
            v = float(p.get("state"))
        except (TypeError, ValueError):
            continue  # unknown, unavailable
        when = parse(p.get("last_changed") or p.get("last_updated"))
        if when <= start + timedelta(seconds=1):
            continue  # the state carried over from before the window, not a reading in it
        by_day.setdefault(when.astimezone(tz).date(), []).append((when, v))
    out = {}
    for day, readings in by_day.items():
        vals = [v for _, v in readings]
        value = vals[-1] if how == "latest" else max(vals) if how == "highest" else sum(vals) / len(vals)
        out[day] = (value, readings[-1][0])
    return out


def _hours(gap: timedelta) -> str:
    minutes = round(gap.total_seconds() / 60)
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} h {m} min"
    if h:
        return f"{h} hour{'s' if h != 1 else ''}"
    return f"{m} minutes"


def _join(names: list[str]) -> str:
    if len(names) <= 1:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " and " + names[-1]
