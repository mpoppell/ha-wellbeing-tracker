"""Handing over to Stimworld: whether Wellbeing has handed its log to Stimworld, and since when.
Once handed over, Wellbeing stops planning, sending and answering reminders and refuses changes;
its screens stay readable and the Awake switch keeps working. Taking back undoes it."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

FILE = "handover.json"
MOVED = "Your health log is in Stimworld now"


class Handover:
    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / FILE

    def state(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None

    def hand_over(self, user_id: str) -> dict:
        state = {"to": "Stimworld", "user_id": user_id, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(self.path)
        return state

    def take_back(self) -> None:
        self.path.unlink(missing_ok=True)
