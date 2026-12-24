"""Planning doses (engine)
For: making each day's dose reminders from the schedules, and moving them through waiting, due, missed and expired.
Remember: a medicine logged in the early window before a dose is linked to that dose."""

from __future__ import annotations

from datetime import datetime
from datetime import time
from datetime import timedelta
import json
from ..schedule import amount_at
from ..schedule import due_times
from ..schedule import schedule_settings
from .basics import Outbox, iso, parse


class PlanningPart:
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
