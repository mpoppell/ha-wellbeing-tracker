"""Engine basics (engine)
For: how often the engine reads Home Assistant, the event and notification names, the outbox, and small helpers for amounts and times.
Remember: every notification's action starts with ACTION_PREFIX; change it and old notifications stop working."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import logging


log = logging.getLogger("app.engine")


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
