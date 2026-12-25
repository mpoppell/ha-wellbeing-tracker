"""Engine (engine)
For: Wellbeing's reminders and readings over time: Engine puts its parts together, and this file names everything the old engine.py offered.
Remember: add a method to the part for its job, not here."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Callable
from zoneinfo import ZoneInfo
import asyncio
from ..db import Database
from .people import PeoplePart
from .running import RunningPart
from .planning import PlanningPart
from .wake import WakePart
from .sending import SendingPart
from .answers import AnswersPart
from .undoing import UndoingPart
from .checkins import CheckinsPart
from .water import WaterPart
from .good import GoodPart
from .delivery import DeliveryPart
from .supplies import SuppliesPart
from .todos import TodosPart
from .nights import NightsPart
from .sleep_view import SleepViewPart
from .overview import OverviewPart
from .basics import ACTION_PREFIX, CONDITIONS_EVERY, ESTIMATES, EVENT_TYPE, FRACTIONS, Outbox, RANK_SQL, SOURCE_SYNC_EVERY, TOGGLE_ECHO, UNDO_WINDOW, _DryRun, _fmt, _hours, _join, amount_text, day_values, dose_quantity, fmt_quantity, guess_charger, iso, log, parse  # noqa: F401


class Engine(PeoplePart, RunningPart, PlanningPart, WakePart, SendingPart, AnswersPart, UndoingPart, CheckinsPart, WaterPart, GoodPart, DeliveryPart, SuppliesPart, TodosPart, NightsPart, SleepViewPart, OverviewPart):
    GOOD_THING_WINDOW = timedelta(minutes=90)  # a prompt is only sent this long after its time

    SUPPLY_TITLES = {
        "out": "You're out of {name}",
        "low": "{name} is running low",
        "script": "Book a doctor's visit for {name}",
    }

    TODO_TITLES = {
        "refill": "Refill {name}",
        "script": "See your doctor for a new {name} script",
    }

    GRACE = timedelta(minutes=2)  # a just-added item may not be on the list yet when it's read

    # Which night counts for a morning: yours, then Sleep as Android, then Home Assistant's Awake
    # switch, then the estimate from your home, then Android's.
    SLEEP_PRIORITY = {"you": 0, "removed": 0, "sleep_as_android": 1, "awake_switch": 2, "home": 3, "android": 4}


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
        self.handed_over = False  # handed to Stimworld: no planning, sending or answering (see handover.py)
        self._wake_seen: dict[str, str] = {}    # user -> charger last_changed already looked at
        self._wake_guess: dict[str, str] = {}   # user -> charging sensor found from their phone
        self._wake_warned: set[tuple[str, str]] = set()  # (user, day) already told there's no charger
