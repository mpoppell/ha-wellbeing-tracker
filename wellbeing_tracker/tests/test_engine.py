"""Reminder engine tests with a fake Home Assistant and a controllable clock (Sydney time)."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.db import Database
from app.engine import Engine
from app.trackers import ValidationError

SYD = ZoneInfo("Australia/Sydney")


class FakeHA:
    def __init__(self):
        self.calls = []
        self.events = []
        self.states = [{"entity_id": "person.pops", "state": "home", "attributes": {"user_id": "u1"}}]
        self.todo_items = {}

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        return True

    async def fire_event(self, event_type, data):
        self.events.append(data)
        return True

    async def get_states(self):
        return self.states

    todo_items: dict = {}

    async def get_todo_items(self, entity_id):
        return self.todo_items.get(entity_id)  # None: a list the test hasn't set up, so not read

    # helpers for assertions
    def notifications(self, service="mobile_app_s26u"):
        return [d for (dom, svc, d) in self.calls if dom == "notify" and svc == service
                and d.get("message") != "clear_notification"]

    def clears(self, service="mobile_app_s26u"):
        return [d["data"]["tag"] for (dom, svc, d) in self.calls if dom == "notify" and svc == service
                and d.get("message") == "clear_notification"]

    def stages(self):
        return [e["stage"] for e in self.events]

    def reset(self):
        self.calls.clear()
        self.events.clear()


class Clock:
    def __init__(self, local: str):
        self.now = datetime.fromisoformat(local).replace(tzinfo=SYD)

    def __call__(self):
        return self.now

    def set(self, local: str):
        self.now = datetime.fromisoformat(local).replace(tzinfo=SYD)

    def advance(self, minutes: float):
        self.now += timedelta(minutes=minutes)


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "w.db")
    db.migrate()
    db.touch_user("u1", "matt", "Matthew Poppell")
    ha = FakeHA()
    clock = Clock("2026-10-14T06:00")
    engine = Engine(db, ha, tz=SYD, panel_path="/882b0587_wellbeing_tracker", clock=clock)
    engine.save_person("u1", {"devices": ["mobile_app_s26u", "mobile_app_tablet"]})

    def med(name, **cfg):
        return db.create_tracker("u1", {"kind": "medication", "name": name, "config": cfg})

    return db, ha, clock, engine, med


def run(coro):
    return asyncio.run(coro)


def schedule(engine, tid, enabled=True, **settings):
    return run(engine.save_schedule("u1", tid, enabled, settings))


def dose_rows(db, tid):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM doses WHERE tracker_id = ? ORDER BY due_at", (tid,))]


def test_doses_generated_for_today_and_tomorrow(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse", dose="30", unit="mg")
    schedule(engine, v["id"], times=["07:00", "13:00"])
    doses = dose_rows(db, v["id"])
    assert [(d["local_day"], d["local_time"]) for d in doses] == [
        ("2026-10-14", "07:00"), ("2026-10-14", "13:00"), ("2026-10-15", "07:00"), ("2026-10-15", "13:00")]
    # stored in UTC: 7am Sydney (AEDT, +11) is 8pm UTC the day before
    assert doses[0]["due_at"] == "2026-10-13T20:00:00+00:00"


def test_times_already_passed_today_are_not_reminded(env):
    db, ha, clock, engine, med = env
    clock.set("2026-10-14T16:00")
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    assert [d["local_day"] for d in dose_rows(db, v["id"])] == ["2026-10-15"]
    assert ha.notifications() == []


def test_reminder_sent_to_every_device_with_actions(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse", dose="30", unit="mg", notes="With breakfast")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    for phone in ("mobile_app_s26u", "mobile_app_tablet"):
        [n] = ha.notifications(phone)
        assert n["title"] == "Time for Vyvanse"
        assert n["message"] == "Vyvanse 30 mg. With breakfast"
        actions = [a["title"] for a in n["data"]["actions"]]
        assert actions == ["Taken", "Snooze 15 min", "Skip"]
        assert n["data"]["actions"][2]["behavior"] == "textInput"
        assert n["data"]["persistent"] is True
        assert n["data"]["channel"] == "Medication reminders"
        assert n["data"]["clickAction"] == "/882b0587_wellbeing_tracker"
    assert ha.stages() == ["sent"]


def test_firmly_repeats_every_10_minutes_then_stops(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="firmly")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    clock.advance(5)
    run(engine.tick())
    assert len(ha.notifications()) == 1
    for _ in range(10):
        clock.advance(10)
        run(engine.tick())
    sent = ha.notifications()
    assert len(sent) == 7  # first + 6 repeats
    assert sent[1]["message"].startswith("Due since 7am.")
    assert ha.stages().count("repeated") == 6


def test_once_only_and_custom(env):
    db, ha, clock, engine, med = env
    a = med("A")
    b = med("B")
    schedule(engine, a["id"], times=["07:00"], nag="once")
    schedule(engine, b["id"], times=["08:00"], nag="custom", nag_every=5, nag_repeats=2)
    clock.set("2026-10-14T07:00")
    for _ in range(36):  # 7:00 to 9:55
        run(engine.tick())
        clock.advance(5)
    titles = [n["title"] for n in ha.notifications()]
    assert titles.count("Time for A") == 1
    assert titles.count("Time for B") == 3


def test_taken_from_notification(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], linked_entity="input_boolean.vyvanse_taken",
             linked_time_entity="input_datetime.vyvanse_taken_time")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    clock.set("2026-10-14T07:04")
    ha.reset()
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_TAKEN_{rid}"}))

    d = dose_rows(db, v["id"])[0]
    assert d["status"] == "taken" and d["resolved_by"] == "notification"
    entries = db.list_entries("u1", "2026-10-14", "2026-10-14")
    assert len(entries) == 1 and entries[0]["logged_at"] == "2026-10-14T07:04:00+11:00"
    assert entries[0]["source"] == "notification"
    # cleared on both phones, undo offered, toggle and time helper updated
    assert ha.clears("mobile_app_s26u") == [f"wbt-reminder-{rid}"]
    assert ha.clears("mobile_app_tablet") == [f"wbt-reminder-{rid}"]
    [undo] = ha.notifications()
    assert undo["title"] == "Vyvanse taken at 7:04am"
    assert undo["data"]["timeout"] == 60
    assert ("input_boolean", "turn_on", {"entity_id": "input_boolean.vyvanse_taken"}) in ha.calls
    assert ("input_datetime", "set_datetime", {"entity_id": "input_datetime.vyvanse_taken_time",
                                                 "datetime": "2026-10-14 07:04:00"}) in ha.calls
    assert ha.stages() == ["taken"]
    # no more nagging
    ha.reset()
    clock.advance(30)
    run(engine.tick())
    assert ha.notifications() == []


def test_undo_puts_it_back(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], linked_entity="input_boolean.vyvanse_taken")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.answer_reminder(rid, "TAKEN"))
    clock.advance(1)
    ha.reset()
    run(engine.answer_reminder(rid, "UNDO"))
    assert dose_rows(db, v["id"])[0]["status"] == "due"
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []
    assert ("input_boolean", "turn_off", {"entity_id": "input_boolean.vyvanse_taken"}) in ha.calls
    assert f"wbt-undo-{rid}" in ha.clears()
    run(engine.tick())
    [again] = ha.notifications()
    assert again["title"] == "Time for Vyvanse"
    assert "undone" in ha.stages()


def test_undo_expires(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.answer_reminder(rid, "TAKEN"))
    clock.advance(20)
    run(engine.answer_reminder(rid, "UNDO"))
    assert dose_rows(db, v["id"])[0]["status"] == "taken"


def test_undo_can_be_turned_off(env):
    db, ha, clock, engine, med = env
    engine.save_person("u1", {"devices": ["mobile_app_s26u"], "undo": False})
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    ha.reset()
    run(engine.answer_reminder(dose_rows(db, v["id"])[0]["reminder_id"], "TAKEN"))
    assert ha.notifications() == []


def test_snooze_then_comes_back(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="once")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    ha.reset()
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_SNOOZE_{rid}"}))
    assert ha.clears() == [f"wbt-reminder-{rid}"]
    assert ha.stages() == ["snoozed"]
    clock.advance(14)
    run(engine.tick())
    assert ha.notifications() == []
    clock.advance(1)
    run(engine.tick())
    assert len(ha.notifications()) == 1  # snooze always brings it back, even with "once"


def test_skip_with_reason(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.handle_event("mobile_app_notification_action",
                            {"action": f"WBT_SKIP_{rid}", "reply_text": "Ran out"}))
    d = dose_rows(db, v["id"])[0]
    assert d["status"] == "skipped" and d["reason"] == "Ran out"
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []


def test_ignores_other_actions_and_stale_buttons(env):
    db, ha, clock, engine, med = env
    run(engine.handle_event("mobile_app_notification_action", {"action": "VYVANSE_COMPLETE"}))
    run(engine.handle_event("mobile_app_notification_action", {"action": "WBT_TAKEN_999"}))
    assert ha.calls == []
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.answer_reminder(rid, "TAKEN"))
    ha.reset()
    run(engine.answer_reminder(rid, "TAKEN"))  # tapped again on a second device
    assert ha.clears() == [f"wbt-reminder-{rid}"]
    assert len(db.list_entries("u1", "2026-10-14", "2026-10-14")) == 1


def test_grouped_doses_share_one_notification(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse", dose="30", unit="mg")
    d = med("Dex", dose="5", unit="mg")
    schedule(engine, v["id"], times=["07:00"])
    schedule(engine, d["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "Time for your 7am medications"
    assert n["message"] == "Vyvanse 30 mg\nDex 5 mg"
    # take one in the app: the notification updates quietly to the other
    ha.reset()
    run(engine.answer_dose("u1", dose_rows(db, v["id"])[0]["id"], "taken"))
    [upd] = ha.notifications()
    assert upd["message"] == "Dex 5 mg" and upd["data"]["alert_once"] is True
    ha.reset()
    run(engine.answer_dose("u1", dose_rows(db, d["id"])[0]["id"], "skip", "Not needed"))
    assert ha.clears() == [n["data"]["tag"]]


def test_grouping_can_be_turned_off(env):
    db, ha, clock, engine, med = env
    engine.save_person("u1", {"devices": ["mobile_app_s26u"], "group_doses": False})
    for name in ("Vyvanse", "Dex"):
        schedule(engine, med(name)["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    assert sorted(n["title"] for n in ha.notifications()) == ["Time for Dex", "Time for Vyvanse"]


def test_logged_early_means_no_reminder(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T06:30")
    db.save_checkin("u1", "2026-10-14T06:30:00+11:00", [{"tracker_id": v["id"]}])
    run(engine.tick())
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    assert ha.notifications() == []
    d = dose_rows(db, v["id"])[0]
    assert d["status"] == "taken" and d["resolved_by"] == "early"


def test_logged_too_early_does_not_count(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["13:00"], early_window=60)
    db.save_checkin("u1", "2026-10-14T06:30:00+11:00", [{"tracker_id": v["id"]}])
    clock.set("2026-10-14T13:00")
    run(engine.tick())
    assert len(ha.notifications()) == 1


def test_checkin_answers_due_dose(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    clock.set("2026-10-14T07:20")
    saved = db.save_checkin("u1", "2026-10-14T07:20:00+11:00", [{"tracker_id": v["id"]}])["saved"]
    ha.reset()
    run(engine.medication_logged("u1", saved))
    d = dose_rows(db, v["id"])[0]
    assert d["status"] == "taken" and d["entry_id"] == saved[0]["id"]
    assert len(ha.clears()) == 1
    assert len(db.list_entries("u1", "2026-10-14", "2026-10-14")) == 1  # no duplicate entry


def test_latest_time_turns_into_last_call(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="gently", latest_time="11:00")
    clock.set("2026-10-14T07:00")
    for _ in range(8):  # 7:00 to 10:30 in 30 minute steps
        run(engine.tick())
        clock.advance(30)
    clock.set("2026-10-14T11:00")
    ha.reset()
    run(engine.tick())
    [last] = ha.notifications()
    assert last["title"] == "It's past 11am for Vyvanse"
    assert [a["title"] for a in last["data"]["actions"]] == ["Taken", "Skip today"]
    assert "last_call" in ha.stages()
    assert len(ha.clears()) == 1  # the old reminder went away
    ha.reset()
    clock.advance(60)
    run(engine.tick())
    assert ha.notifications() == []  # asked once, no more nagging


def test_missed_at_end_of_day(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="once")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    ha.reset()
    clock.set("2026-10-15T00:01")
    run(engine.tick())
    assert dose_rows(db, v["id"])[0]["status"] == "missed"
    assert "missed" in ha.stages()
    assert ha.clears() == [f"wbt-reminder-{rid}"]


def test_twice_daily_older_dose_missed_when_next_is_due(env):
    db, ha, clock, engine, med = env
    v = med("Dex")
    schedule(engine, v["id"], times=["07:00", "12:00"], nag="once")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    clock.set("2026-10-14T12:00")
    run(engine.tick())
    statuses = [d["status"] for d in dose_rows(db, v["id"])[:2]]
    assert statuses == ["missed", "due"]


def test_hard_to_miss_escalates_with_alarm_and_announcement(env):
    db, ha, clock, engine, med = env
    engine.save_person("u1", {"devices": ["mobile_app_s26u"], "speakers": ["media_player.echo_show"],
                              "tts_entity": "tts.home_assistant_cloud"})
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="firmly", hard_to_miss=True, hard_after=3, announce=True)
    clock.set("2026-10-14T07:00")
    for _ in range(4):
        run(engine.tick())
        clock.advance(10)
    channels = [n["data"]["channel"] for n in ha.notifications()]
    assert channels == ["Medication reminders", "Medication reminders", "alarm_stream", "alarm_stream"]
    speaks = [d for (dom, svc, d) in ha.calls if (dom, svc) == ("tts", "speak")]
    assert len(speaks) == 1
    assert speaks[0]["message"] == "Matthew, it's time for your Vyvanse."
    assert speaks[0]["media_player_entity_id"] == ["media_player.echo_show"]
    assert ha.stages().count("escalated") == 1


def test_no_announcement_when_away_or_in_quiet_hours(env):
    db, ha, clock, engine, med = env
    ha.states[0]["state"] = "not_home"
    engine.save_person("u1", {"devices": ["mobile_app_s26u"], "speakers": ["media_player.echo_show"],
                              "tts_entity": "tts.piper", "quiet": {"enabled": True, "start": "22:00", "end": "07:30"}})
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="custom", nag_every=10, nag_repeats=5,
             hard_to_miss=True, hard_after=1, announce=True)
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    n = ha.notifications()[0]
    assert n["data"]["channel"] == "Urgent medication reminders"  # quiet hours: no alarm sound
    assert not [c for c in ha.calls if c[0] == "tts"]
    clock.set("2026-10-14T07:40")
    run(engine.tick())
    assert ha.notifications()[-1]["data"]["channel"] == "alarm_stream"
    assert not [c for c in ha.calls if c[0] == "tts"]  # still away


def test_linked_toggle_counts_as_taken(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], linked_entity="input_boolean.vyvanse_taken")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    ha.reset()
    clock.advance(3)
    run(engine.handle_event("state_changed", {
        "entity_id": "input_boolean.vyvanse_taken",
        "old_state": {"state": "off"}, "new_state": {"state": "on"}}))
    d = dose_rows(db, v["id"])[0]
    assert d["status"] == "taken" and d["resolved_by"] == "toggle"
    assert len(ha.clears()) == 1
    assert not [c for c in ha.calls if c[0] == "input_boolean"]  # doesn't switch it again


def test_own_toggle_change_is_not_double_counted(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], linked_entity="input_boolean.vyvanse_taken")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    run(engine.answer_reminder(dose_rows(db, v["id"])[0]["reminder_id"], "TAKEN"))
    run(engine.handle_event("state_changed", {
        "entity_id": "input_boolean.vyvanse_taken",
        "old_state": {"state": "off"}, "new_state": {"state": "on"}}))
    assert len(db.list_entries("u1", "2026-10-14", "2026-10-14")) == 1


def test_toggle_before_reminder_logs_early(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], linked_entity="input_boolean.vyvanse_taken")
    clock.set("2026-10-14T06:45")
    run(engine.toggle_turned_on("input_boolean.vyvanse_taken"))
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    assert ha.notifications() == []
    assert dose_rows(db, v["id"])[0]["status"] == "taken"


def test_turning_reminders_off_cancels_due_and_clears(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    ha.reset()
    schedule(engine, v["id"], enabled=False, times=["07:00"])
    assert dose_rows(db, v["id"])[0]["status"] == "cancelled"
    assert ha.clears() == [f"wbt-reminder-{rid}"]
    clock.set("2026-10-15T07:00")
    run(engine.tick())
    assert ha.notifications() == []


def test_changing_times_replaces_future_doses(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    schedule(engine, v["id"], times=["08:30"])
    assert [d["local_time"] for d in dose_rows(db, v["id"])] == ["08:30", "08:30"]


def test_weekday_and_interval_schedules(env):
    db, ha, clock, engine, med = env
    a = med("Weekdays")
    b = med("Every3")
    schedule(engine, a["id"], times=["07:00"], days={"mode": "weekdays", "weekdays": [5, 6]})
    schedule(engine, b["id"], times=["07:00"], days={"mode": "interval", "every": 3, "start": "2026-10-12"})
    # 14 Oct 2026 is a Wednesday, 15th Thursday: no weekend doses yet
    assert dose_rows(db, a["id"]) == []
    assert [d["local_day"] for d in dose_rows(db, b["id"])] == ["2026-10-15"]


def test_schedule_validation(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    for bad in (
        {"times": []},
        {"times": ["7am"]},
        {"times": ["07:00"], "days": {"mode": "weekdays", "weekdays": []}},
        {"times": ["07:00"], "days": {"mode": "interval", "every": 1, "start": "2026-10-01"}},
        {"times": ["07:00"], "nag": "loudly"},
        {"times": ["07:00"], "latest_time": "06:00"},
        {"times": ["07:00"], "linked_entity": "switch.kettle"},
    ):
        with pytest.raises(ValidationError):
            schedule(engine, v["id"], **bad)
    mood = [t for t in db.list_trackers("u1") if t["key"] == "mood"][0]
    with pytest.raises(ValidationError):
        schedule(engine, mood["id"], times=["07:00"])


def test_doses_today_for_the_app(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse", dose="30", unit="mg")
    schedule(engine, v["id"], times=["07:00", "13:00"], latest_time="15:00")
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.answer_reminder(rid, "SNOOZE"))
    today = engine.doses_today("u1")
    assert [(d["time"], d["status"]) for d in today] == [("07:00", "due"), ("13:00", "scheduled")]
    assert today[0]["snoozed_until"] == "07:15"
    assert today[0]["amount"] == "30 mg"
    assert today[0]["latest"] == "15:00"


def test_hidden_medication_is_not_reminded(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    db.update_tracker("u1", v["id"], {"hidden": True})
    schedule(engine, v["id"], times=["07:00"])
    assert dose_rows(db, v["id"]) == []


# ----- "after another dose" schedules -----

def after_rules(engine, tid, rules, **extra):
    return schedule(engine, tid, mode="after", after=[{"tracker_id": a, "minutes": m} for a, m in rules], **extra)


def chain_env(env, max_per_day=2, **extra):
    db, ha, clock, engine, med = env
    v = med("Vyvanse", dose="30", unit="mg")
    d = med("Dex", dose="5", unit="mg")
    schedule(engine, v["id"], times=["07:00"])
    after_rules(engine, d["id"], [(v["id"], 7 * 60), (d["id"], 3 * 60)], max_per_day=max_per_day, **extra)
    return v, d


def test_dex_seven_hours_after_vyvanse_then_three_hours_after_dex(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env)
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    clock.set("2026-10-14T07:04")
    run(engine.answer_reminder(dose_rows(db, v["id"])[0]["reminder_id"], "TAKEN"))
    run(engine.tick())
    [dex1] = dose_rows(db, d["id"])
    assert (dex1["local_time"], dex1["status"], dex1["derived"]) == ("14:04", "scheduled", 1)

    ha.reset()
    clock.set("2026-10-14T14:04")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "Time for Dex"
    assert n["message"] == "Dex 5 mg\n7 hours after your Vyvanse at 7:04am"

    clock.set("2026-10-14T14:10")
    run(engine.answer_reminder(dex1["reminder_id"] or dose_rows(db, d["id"])[0]["reminder_id"], "TAKEN"))
    run(engine.tick())
    dex2 = dose_rows(db, d["id"])[1]
    assert dex2["local_time"] == "17:10"

    ha.reset()
    clock.set("2026-10-14T17:10")
    run(engine.tick())
    assert ha.notifications()[0]["message"].endswith("3 hours after your Dex at 2:10pm")
    clock.set("2026-10-14T17:12")
    run(engine.answer_reminder(dose_rows(db, d["id"])[1]["reminder_id"], "TAKEN"))
    run(engine.tick())
    assert len(dose_rows(db, d["id"])) == 2  # daily limit of 2 reached: chain stops


def test_chain_follows_check_in_logging_and_toggles(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env)
    # Vyvanse logged from the Check-in screen before its reminder
    clock.set("2026-10-14T06:50")
    db.save_checkin("u1", "2026-10-14T06:50:00+11:00", [{"tracker_id": v["id"]}])
    run(engine.tick())
    assert dose_rows(db, d["id"])[0]["local_time"] == "13:50"


def test_dex_taken_early_restarts_the_clock_from_then(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env, max_per_day=3)
    clock.set("2026-10-14T07:00")
    db.save_checkin("u1", "2026-10-14T07:00:00+11:00", [{"tracker_id": v["id"]}])
    run(engine.tick())  # Dex due 14:00
    clock.set("2026-10-14T13:00")
    db.save_checkin("u1", "2026-10-14T13:00:00+11:00", [{"tracker_id": d["id"]}])
    run(engine.tick())
    clock.set("2026-10-14T14:00")
    run(engine.tick())
    rows = dose_rows(db, d["id"])
    assert rows[0]["status"] == "taken" and rows[0]["resolved_by"] == "early"
    assert ha.notifications() == []
    run(engine.tick())
    assert dose_rows(db, d["id"])[1]["local_time"] == "16:00"  # 3 h after 1pm, not after 2pm


def test_old_log_does_not_create_overdue_reminder(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env, max_per_day=5, early_window=60)
    clock.set("2026-10-14T07:00")
    db.save_checkin("u1", "2026-10-14T07:00:00+11:00", [{"tracker_id": v["id"]}])
    run(engine.tick())  # Dex due 14:00
    clock.set("2026-10-14T09:00")
    db.save_checkin("u1", "2026-10-14T09:00:00+11:00", [{"tracker_id": d["id"]}])  # outside early window
    run(engine.tick())
    clock.set("2026-10-14T14:00")
    run(engine.tick())
    clock.set("2026-10-14T14:05")
    run(engine.answer_reminder(dose_rows(db, d["id"])[0]["reminder_id"], "TAKEN"))
    run(engine.tick())
    times = [r["local_time"] for r in dose_rows(db, d["id"])]
    assert times == ["14:00", "17:05"]  # nothing for 12:00 (9am + 3h)


def test_latest_time_stops_the_chain(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env, max_per_day=None, latest_time="16:00")
    clock.set("2026-10-14T08:30")
    db.save_checkin("u1", "2026-10-14T08:30:00+11:00", [{"tracker_id": v["id"]}])
    run(engine.tick())
    assert dose_rows(db, d["id"])[0]["local_time"] == "15:30"
    clock.set("2026-10-14T15:30")
    run(engine.tick())
    run(engine.answer_reminder(dose_rows(db, d["id"])[0]["reminder_id"], "TAKEN"))
    run(engine.tick())
    assert len(dose_rows(db, d["id"])) == 1  # 18:30 would be past 4pm


def test_undoing_the_anchor_removes_the_follow_up(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env)
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    run(engine.answer_reminder(rid, "TAKEN"))
    run(engine.tick())
    assert len(dose_rows(db, d["id"])) == 1
    clock.advance(1)
    run(engine.answer_reminder(rid, "UNDO"))
    run(engine.tick())
    assert dose_rows(db, d["id"]) == []


def test_anchor_before_setup_is_ignored(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    d = med("Dex")
    clock.set("2026-10-14T07:00")
    db.save_checkin("u1", "2026-10-14T07:00:00+11:00", [{"tracker_id": v["id"]}])
    clock.set("2026-10-14T15:00")
    after_rules(engine, d["id"], [(v["id"], 7 * 60)])  # 7am + 7h = 2pm, already past
    run(engine.tick())
    assert dose_rows(db, d["id"]) == []


def test_after_rules_validation(env):
    db, ha, clock, engine, med = env
    d = med("Dex")
    mood = [t for t in db.list_trackers("u1") if t["key"] == "mood"][0]
    with pytest.raises(ValidationError):
        schedule(engine, d["id"], mode="after", after=[])
    with pytest.raises(ValidationError):
        after_rules(engine, d["id"], [(d["id"], 0)])
    with pytest.raises(ValidationError):
        after_rules(engine, d["id"], [(mood["id"], 60)])
    db.touch_user("u2", "k", "Kayla")
    kmed = db.create_tracker("u2", {"kind": "medication", "name": "Theirs"})
    with pytest.raises(Exception):
        after_rules(engine, d["id"], [(kmed["id"], 60)])


# ----- check-in reminders -----

def checkins_on(engine, **c):
    return engine.save_person("u1", {"checkins": {"enabled": True, **c}})


def checkin_rows(db):
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM checkins ORDER BY due_at")]


def test_checkin_reminder_with_quick_mood_buttons(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00", "20:00"])
    clock.set("2026-10-14T09:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "Time to check in"
    assert [a["title"] for a in n["data"]["actions"]] == ["Good", "Okay", "Bad"]
    assert n["data"]["channel"] == "Check-in reminders"
    assert "persistent" not in n["data"]  # check-ins can always be swiped away
    rid = checkin_rows(db)[0]["reminder_id"]

    ha.reset()
    clock.advance(2)
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_MOOD_8_{rid}"}))
    [entry] = db.list_entries("u1", "2026-10-14", "2026-10-14")
    mood = [t for t in db.list_trackers("u1") if t["key"] == "mood"][0]
    assert entry["tracker_id"] == mood["id"] and entry["value_num"] == 8 and entry["source"] == "notification"
    assert checkin_rows(db)[0]["status"] == "done"
    assert ha.clears() == [f"wbt-reminder-{rid}"]
    [undo] = ha.notifications()
    assert undo["title"] == "Mood logged: Good"
    assert ha.events[-1]["type"] == "checkin" and ha.events[-1]["stage"] == "checked_in"

    run(engine.answer_reminder(rid, "UNDO"))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []
    assert checkin_rows(db)[0]["status"] == "due"


def test_checkin_snooze_and_not_now_buttons(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00"], buttons="snooze")
    clock.set("2026-10-14T09:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert [a["title"] for a in n["data"]["actions"]] == ["Snooze 15 min", "Not now"]
    rid = checkin_rows(db)[0]["reminder_id"]
    run(engine.answer_reminder(rid, "SNOOZE"))
    ha.reset()
    clock.advance(15)
    run(engine.tick())
    assert ha.notifications()[0]["title"] == "Reminder: time to check in"
    run(engine.answer_reminder(rid, "SKIP"))
    assert checkin_rows(db)[0]["status"] == "skipped"


def test_no_checkin_reminder_if_just_checked_in(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00"], skip_if_recent=60)
    clock.set("2026-10-14T08:30")
    mood = [t for t in db.list_trackers("u1") if t["key"] == "mood"][0]
    with db.connect() as conn:  # an entry saved from the Check-in screen at 8:30
        conn.execute(
            "INSERT INTO entries (user_id, tracker_id, day, logged_at, value_num, source, created_at, updated_at) "
            "VALUES ('u1', ?, '2026-10-14', '2026-10-14T08:30:00+11:00', 3, 'app', ?, ?)",
            (mood["id"], "2026-10-13T21:30:00+00:00", "2026-10-13T21:30:00+00:00"))
    clock.set("2026-10-14T09:00")
    run(engine.tick())
    assert ha.notifications() == []
    assert checkin_rows(db)[0]["resolved_by"] == "early"


def test_checking_in_on_screen_clears_reminder(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00"])
    clock.set("2026-10-14T09:00")
    run(engine.tick())
    rid = checkin_rows(db)[0]["reminder_id"]
    ha.reset()
    run(engine.checkin_logged("u1"))
    assert checkin_rows(db)[0]["status"] == "done"
    assert ha.clears() == [f"wbt-reminder-{rid}"]


def test_checkin_reminder_repeats_then_expires(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00"], nag="custom", nag_every=30, nag_repeats=1, expire_after=120)
    clock.set("2026-10-14T09:00")
    for _ in range(5):
        run(engine.tick())
        clock.advance(30)
    assert len(ha.notifications()) == 2
    assert checkin_rows(db)[0]["status"] == "expired"
    assert ha.stages()[-1] == "expired"


def test_turning_checkins_off_and_changing_times(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["09:00", "20:00"])
    run(engine.tick())
    assert [r["local_time"] for r in checkin_rows(db)] == ["09:00", "20:00", "09:00", "20:00"]
    engine.save_person("u1", {"checkins": {"times": ["12:00"]}})
    run(engine.tick())
    assert [r["local_time"] for r in checkin_rows(db)] == ["12:00", "12:00"]
    engine.save_person("u1", {"checkins": {"enabled": False}})
    clock.set("2026-10-14T12:00")
    run(engine.tick())
    assert ha.notifications() == []


def test_saving_one_setting_keeps_the_others(env):
    db, ha, clock, engine, med = env
    checkins_on(engine, times=["07:30"])
    engine.save_person("u1", {"snooze_minutes": 20})
    s = engine.get_person("u1")
    assert s["checkins"]["enabled"] is True and s["checkins"]["times"] == ["07:30"]
    assert s["devices"] == ["mobile_app_s26u", "mobile_app_tablet"]


def test_checkin_validation(env):
    db, ha, clock, engine, med = env
    for bad in ({"times": []}, {"buttons": "lots"}, {"expire_after": 5}, {"days": {"mode": "weekdays", "weekdays": []}}):
        with pytest.raises(ValidationError):
            engine.save_person("u1", {"checkins": bad})


# ----- water reminders -----

def water_on(engine, **h):
    return engine.save_person("u1", {"hydration": {"enabled": True, **h}})


def water(db):
    return [t for t in db.list_trackers("u1") if t["key"] == "water"][0]


def test_water_reminder_after_two_hours_without_a_drink(env):
    db, ha, clock, engine, med = env
    water_on(engine, every=120, start="09:00", end="21:00")
    clock.set("2026-10-14T10:59")
    run(engine.tick())
    assert ha.notifications() == []
    clock.set("2026-10-14T11:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "Time for some water"
    assert n["message"] == "0 of 8 glasses so far today. Tap how much you've just had."
    assert [a["title"] for a in n["data"]["actions"]] == ["+1 glass", "+2 glasses", "Snooze 15 min"]
    rid = int(n["data"]["tag"].rsplit("-", 1)[1])

    ha.reset()
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_WATER_2_{rid}"}))
    [entry] = db.list_entries("u1", "2026-10-14", "2026-10-14")
    assert entry["tracker_id"] == water(db)["id"] and entry["value_num"] == 2
    [undo] = ha.notifications()
    assert undo["title"] == "Logged 2 glasses" and undo["message"].startswith("2 of 8 glasses today.")
    run(engine.answer_reminder(rid, "UNDO"))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []


def test_water_adds_to_todays_count(env):
    db, ha, clock, engine, med = env
    water_on(engine, every=60)
    clock.set("2026-10-14T09:30")
    db.save_checkin("u1", "2026-10-14T09:30:00+11:00", [{"tracker_id": water(db)["id"], "value_num": 3}])
    with db.connect() as conn:  # the database stamps with the real clock; use the test's 9:30am
        conn.execute("UPDATE entries SET created_at = ?, updated_at = ?", ("2026-10-13T22:30:00+00:00",) * 2)
    clock.set("2026-10-14T10:30")
    run(engine.tick())
    rid = int(ha.notifications()[0]["data"]["tag"].rsplit("-", 1)[1])
    assert ha.notifications()[0]["message"].startswith("3 of 8 glasses")
    run(engine.answer_reminder(rid, "WATER_1"))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14")[0]["value_num"] == 4
    run(engine.answer_reminder(rid, "UNDO"))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14")[0]["value_num"] == 3


def test_drinking_resets_the_clock_and_clears_the_reminder(env):
    db, ha, clock, engine, med = env
    water_on(engine, every=120)
    clock.set("2026-10-14T11:00")
    run(engine.tick())
    assert len(ha.notifications()) == 1
    ha.reset()
    clock.set("2026-10-14T11:10")
    db.save_checkin("u1", "2026-10-14T11:10:00+11:00", [{"tracker_id": water(db)["id"], "value_num": 1}])
    with db.connect() as conn:  # stamp it with the test clock, as the real clock would
        conn.execute("UPDATE entries SET created_at = ?, updated_at = ?", ("2026-10-14T00:10:00+00:00",) * 2)
    run(engine.tick())
    assert len(ha.clears()) == 1
    clock.set("2026-10-14T13:09")
    run(engine.tick())
    assert ha.notifications() == []
    clock.set("2026-10-14T13:10")
    run(engine.tick())
    assert len(ha.notifications()) == 1


def test_no_water_reminders_outside_hours_or_once_goal_met(env):
    db, ha, clock, engine, med = env
    water_on(engine, every=60, start="09:00", end="12:00")
    clock.set("2026-10-14T08:59")
    run(engine.tick())
    clock.set("2026-10-14T13:00")
    run(engine.tick())
    assert ha.notifications() == []
    clock.set("2026-10-14T10:00")
    db.save_checkin("u1", "2026-10-14T09:10:00+11:00", [{"tracker_id": water(db)["id"], "value_num": 8}])
    clock.set("2026-10-14T11:30")
    run(engine.tick())
    assert ha.notifications() == []


def test_water_in_ml(env):
    db, ha, clock, engine, med = env
    t = db.create_tracker("u1", {"kind": "factor", "name": "Fluids", "config": {"mode": "amount", "unit": "ml", "goal": 2000}})
    water_on(engine, tracker_id=t["id"], amount=300, every=60)
    clock.set("2026-10-14T10:00")
    run(engine.tick())
    n = ha.notifications()[0]
    assert [a["title"] for a in n["data"]["actions"]][:2] == ["+300 ml", "+600 ml"]
    assert n["message"].startswith("0 of 2000 ml")


def test_water_validation(env):
    db, ha, clock, engine, med = env
    for bad in ({"every": 5}, {"start": "21:00", "end": "09:00"}, {"amount": 0}):
        with pytest.raises(ValidationError):
            engine.save_person("u1", {"hydration": bad})


# ----- editing a logged dose -----

def test_editing_dose_time_moves_the_follow_up(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env)
    clock.set("2026-10-14T07:30")
    saved = db.save_checkin("u1", "2026-10-14T07:00:00+11:00", [{"tracker_id": v["id"]}])["saved"][0]
    run(engine.tick())
    assert dose_rows(db, d["id"])[0]["local_time"] == "14:00"
    db.update_entry("u1", saved["id"], {"logged_at": "2026-10-14T06:30:00+11:00"})
    run(engine.entry_changed("u1", saved["id"]))
    assert [r["local_time"] for r in dose_rows(db, d["id"])] == ["13:30"]


# ----- a different amount at each time -----

def test_different_amount_at_each_time(env):
    db, ha, clock, engine, med = env
    c = med("Clonidine", dose="100", unit="mcg")
    saved = schedule(engine, c["id"], times=[{"time": "19:00", "quantity": 0.5}, {"time": "22:00", "quantity": 1}])
    # the usual amount isn't stored, so changing the usual number later still applies to 10pm
    assert saved["settings"]["times"] == ["19:00", "22:00"]
    assert saved["settings"]["amounts"] == {"19:00": 0.5}
    assert [d["quantity"] for d in dose_rows(db, c["id"])[:2]] == [0.5, None]

    clock.set("2026-10-14T19:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["message"] == "Clonidine ½ dose (50 mcg)"
    rid = dose_rows(db, c["id"])[0]["reminder_id"]
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_TAKEN_{rid}"}))
    [e] = db.list_entries("u1", "2026-10-14", "2026-10-14")
    assert e["value_num"] == 0.5

    ha.reset()
    clock.set("2026-10-14T22:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["message"] == "Clonidine 100 mcg"
    today = [d for d in engine.doses_today("u1") if d["local_day"] == "2026-10-14"]
    assert [(d["time"], d["quantity"], d["amount"]) for d in today] == [
        ("19:00", 0.5, "½ dose (50 mcg)"), ("22:00", 1, "100 mcg")]


def test_amount_uses_usual_number_and_counted_as(env):
    db, ha, clock, engine, med = env
    m = med("Magnesium", dose="250", unit="mg", quantity=2, counted_as="tablet")
    schedule(engine, m["id"], times=["08:00", "20:00"], amounts={"20:00": 1.5})
    clock.set("2026-10-14T08:00")
    run(engine.tick())
    assert ha.notifications()[0]["message"] == "Magnesium 2 tablets (500 mg)"
    today = engine.doses_today("u1")
    assert [d["amount"] for d in today if d["local_day"] == "2026-10-14"] == [
        "2 tablets (500 mg)", "1½ tablets (375 mg)"]


def test_amounts_validated(env):
    db, ha, clock, engine, med = env
    c = med("Clonidine")
    with pytest.raises(ValidationError):
        schedule(engine, c["id"], times=["19:00"], amounts={"19:00": 0})
    with pytest.raises(ValidationError):
        schedule(engine, c["id"], times=[{"time": "19:00", "quantity": 1}, {"time": "19:00", "quantity": 2}])
    # amounts for times that were removed are dropped
    saved = schedule(engine, c["id"], times=["22:00"], amounts={"19:00": 0.5})
    assert saved["settings"]["amounts"] == {}


# ----- pausing every reminder -----

def test_pause_stops_notifications_until_the_time(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"], nag="gently")
    engine.save_person("u1", {"paused_until": "2026-10-14T07:20:00+11:00"})
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    assert ha.notifications() == []
    # still due in the app, and HA automations hear about it
    assert [d["status"] for d in engine.doses_today("u1")][:1] == ["due"]
    assert ha.events[-1]["paused"] is True
    # after the pause the next repeat goes out as normal
    clock.set("2026-10-14T07:30")
    run(engine.tick())
    assert len(ha.notifications()) == 1


def test_pause_can_be_cleared_and_is_validated(env):
    db, ha, clock, engine, med = env
    assert engine.save_person("u1", {"paused_until": "2026-10-20T09:00:00+11:00"})["paused_until"] == "2026-10-20T09:00:00+11:00"
    assert engine.save_person("u1", {"paused_until": None})["paused_until"] is None
    with pytest.raises(ValidationError):
        engine.save_person("u1", {"paused_until": "tomorrow"})


def test_preview_sends_the_real_wording(env):
    db, ha, clock, engine, med = env
    c = med("Clonidine", dose="100", unit="mcg", notes="With water")
    schedule(engine, c["id"], times=["19:00", "22:00"], amounts={"19:00": 0.5})
    engine.save_person("u1", {"paused_until": "2026-10-20T09:00:00+11:00"})  # previews still go out
    assert run(engine.send_preview("u1", c["id"])) == 2
    [n] = ha.notifications()
    assert n["title"] == "Time for Clonidine"
    assert n["message"].startswith("Clonidine ½ dose (50 mcg). With water")
    assert n["data"]["tag"] == "wbt-preview"
    # tapping its buttons does nothing
    run(engine.handle_event("mobile_app_notification_action", {"action": "WBT_TAKEN_0"}))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []


# ----- reminders to anything that can receive a notification -----

def test_reminders_reach_every_kind_of_target(env):
    db, ha, clock, engine, med = env
    engine.save_person("u1", {"devices": ["mobile_app_s26u", "notify.my_phone", "telegram_me", "persistent_notification"]})
    v = med("Vyvanse", dose="30", unit="mg")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    calls = {(d, s): data for d, s, data in ha.calls}
    assert calls[("notify", "mobile_app_s26u")]["data"]["actions"]  # phones get buttons
    assert calls[("notify", "send_message")] == {"entity_id": "notify.my_phone", "title": "Time for Vyvanse",
                                                 "message": "Vyvanse 30 mg\nOpen Wellbeing to answer."}
    assert calls[("notify", "telegram_me")] == {"title": "Time for Vyvanse", "message": "Vyvanse 30 mg\nOpen Wellbeing to answer."}
    bell = calls[("persistent_notification", "create")]
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    assert bell["notification_id"] == f"wbt-reminder-{rid}"

    # answering clears the phone and the bell; others can't be cleared, and get no Undo offer
    ha.reset()
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WBT_TAKEN_{rid}"}))
    sent = [(d, s) for d, s, _ in ha.calls]
    assert ("persistent_notification", "dismiss") in sent
    assert ("notify", "send_message") not in sent and ("notify", "telegram_me") not in sent
    assert len(ha.notifications()) == 1  # the phone's Undo


def test_choosing_targets_is_validated(env):
    db, ha, clock, engine, med = env
    saved = engine.save_person("u1", {"devices": ["notify.my_phone", "persistent_notification"]})
    assert saved["devices"] == ["notify.my_phone", "persistent_notification"]
    with pytest.raises(ValidationError):
        engine.save_person("u1", {"devices": ["light.lounge; rm -rf"]})


# ----- supply and refills -----

def supply_env(env, **settings):
    db, ha, clock, engine, med = env
    c = med("Clonidine", dose="100", unit="mcg", counted_as="tablet")
    engine.save_supply("u1", c["id"], {"enabled": True, "count": 56, "count_at": "2026-10-14T06:00:00+11:00",
                                        "per_day": 2, **settings})
    return c


def test_supply_counts_down_with_logged_doses(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, pack=100, last_refill="2026-09-22", refill_gap=20, repeats=1, expires="2027-06-11")
    db.save_checkin("u1", "2026-10-14T07:00:00+11:00", [{"tracker_id": c["id"], "value_num": 2}])
    st = engine.get_supply("u1", c["id"])["status"]
    assert (st["stock"], st["word"], st["days_left"], st["runs_out_text"]) == (54, "tablets", 27, "10 Nov")
    assert st["refill_from"] is None  # 22 Sep + 20 days has passed
    assert st["alerts"] == []


def test_supply_warnings_follow_your_settings(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, count=16, repeats=0, expires="2026-11-01", warn_low=10, warn_script=14, warn_expiry=30,
                   last_refill="2026-10-10", refill_gap=20)
    st = engine.get_supply("u1", c["id"])["status"]
    assert [(a["kind"], a["level"], a["text"]) for a in st["alerts"]] == [
        ("low", "warning", "8 days left. Refill from 30 Oct"),
        ("script", "warning", "New script needed by 22 Oct"),
    ]
    assert (st["script_by_text"], st["script_reason"]) == ("22 Oct", "last repeat")
    engine.save_supply("u1", c["id"], {"warn_low": 5, "warn_expiry": 7, "warn_script": 3})
    assert engine.get_supply("u1", c["id"])["status"]["alerts"] == []


def test_per_day_comes_from_reminders_until_you_set_it(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, per_day=None)
    schedule(engine, c["id"], times=["19:00", "22:00"], amounts={"19:00": 0.5})
    view = engine.get_supply("u1", c["id"])
    assert view["guess"] == {"per_day": 1.5, "source": "reminders"}
    assert view["status"]["days_left"] == 37
    engine.save_supply("u1", c["id"], {"per_day": 2})
    assert engine.get_supply("u1", c["id"])["status"]["per_day_source"] == "set"


def test_refill_tops_up_and_uses_a_repeat(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, repeats=1, refill_gap=20)
    r = engine.refill("u1", c["id"], {"quantity": 100, "used_repeat": True})
    assert r["status"]["stock"] == 156 and r["settings"]["repeats"] == 0 and r["settings"]["pack"] == 100
    assert r["settings"]["last_refill"] == "2026-10-14"
    assert r["status"]["refill_from_text"] == "3 Nov"
    assert r["previous"]["count"] == 56  # for Undo
    with pytest.raises(ValidationError):
        engine.refill("u1", c["id"], {"quantity": 100, "used_repeat": True})
    r = engine.refill("u1", c["id"], {"quantity": 100, "new_script": {"repeats": 5, "expires": "2027-10-01"}})
    assert (r["settings"]["repeats"], r["settings"]["expires"]) == (5, "2027-10-01")


def test_supply_warnings_are_sent_once_in_the_daytime(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, count=10)
    clock.set("2026-10-14T06:30")
    run(engine.tick())
    assert ha.notifications() == []  # not before 9am
    clock.set("2026-10-14T09:00")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "Clonidine is running low"
    assert n["message"] == "5 days left."
    assert ha.events[-1]["type"] == "supply" and ha.events[-1]["stage"] == "low"
    assert ha.events[-1]["medications"] == ["Clonidine"]
    clock.advance(60)
    run(engine.tick())
    assert len(ha.notifications()) == 1
    # a refill clears it, so it can warn again next time
    engine.refill("u1", c["id"], {"quantity": 100})
    run(engine.tick())
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM supply_alerts").fetchone()[0] == 0


def test_when_to_see_the_doctor(env):
    db, ha, clock, engine, med = env
    # 56 left + 2 repeats of 100 = 256 tablets at 2 a day = 128 days, but the script ends first
    c = supply_env(env, repeats=2, pack=100, expires="2027-01-31")
    st = engine.get_supply("u1", c["id"])["status"]
    assert (st["script_by_text"], st["script_reason"]) == ("31 Jan 2027", "script ends")
    engine.save_supply("u1", c["id"], {"expires": "2027-12-31"})
    st = engine.get_supply("u1", c["id"])["status"]
    assert (st["script_by"], st["script_reason"]) == ("2027-02-19", "repeats run out")
    assert st["alerts"] == []
    engine.save_supply("u1", c["id"], {"expires": "2026-10-01"})
    [alert] = engine.get_supply("u1", c["id"])["status"]["alerts"]
    assert (alert["level"], alert["text"]) == ("danger", "Script expired. See your doctor")


# ----- filled in from Home Assistant -----

def history_ha(ha, entity, unit, points):
    """points: [(local "2026-10-13T08:00", state)]"""
    ha.states.append({"entity_id": entity, "state": str(points[-1][1]), "attributes": {"unit_of_measurement": unit}})

    async def get_history(entity_id, start, end):
        assert entity_id == entity
        return [{"state": str(v), "last_changed": datetime.fromisoformat(t).replace(tzinfo=SYD).isoformat()}
                for t, v in points]
    ha.get_history = get_history


def test_steps_take_the_highest_of_each_day(env):
    db, ha, clock, engine, med = env
    steps = db.create_tracker("u1", {"kind": "factor", "name": "Steps", "config": {
        "mode": "count", "unit": "steps", "source": {"entity_id": "sensor.health_google_health_steps", "value": "highest"}}})
    history_ha(ha, "sensor.health_google_health_steps", "steps", [
        ("2026-10-12T23:59", 9000),  # before the window: ignored
        ("2026-10-13T09:00", 2000), ("2026-10-13T21:00", 8431), ("2026-10-14T00:05", 12), ("2026-10-14T05:30", 344),
    ])
    assert run(engine.sync_sources(days=2)) == 2
    got = {e["day"]: (e["value_num"], e["source"]) for e in db.list_entries("u1", "2026-10-12", "2026-10-14")}
    assert got == {"2026-10-13": (8431, "ha"), "2026-10-14": (344, "ha")}
    # nothing changed, nothing written
    assert run(engine.sync_sources(days=2)) == 0


def test_your_own_answer_wins(env):
    db, ha, clock, engine, med = env
    weight = db.create_tracker("u1", {"kind": "factor", "name": "Weight", "config": {
        "mode": "amount", "unit": "kg", "source": {"entity_id": "sensor.health_google_health_weight", "value": "latest"}}})
    history_ha(ha, "sensor.health_google_health_weight", "kg", [("2026-10-13T07:00", 88.4), ("2026-10-14T06:30", 88.0)])
    db.save_checkin("u1", "2026-10-14T05:00:00+11:00", [{"tracker_id": weight["id"], "value_num": 87.5}])
    run(engine.sync_sources(days=2))
    got = {e["day"]: (e["value_num"], e["source"]) for e in db.list_entries("u1", "2026-10-13", "2026-10-14")}
    assert got == {"2026-10-13": (88.4, "ha"), "2026-10-14": (87.5, "app")}
    # correcting a filled-in day makes it yours
    e = [x for x in db.list_entries("u1", "2026-10-13", "2026-10-13")][0]
    db.update_entry("u1", e["id"], {"value_num": 88.2})
    run(engine.sync_sources(days=2))
    assert db.list_entries("u1", "2026-10-13", "2026-10-13")[0]["value_num"] == 88.2


def test_sleep_minutes_become_hours(env):
    db, ha, clock, engine, med = env
    sleep = next(t for t in db.list_trackers("u1") if t["kind"] == "sleep")
    db.update_tracker("u1", sleep["id"], {"config": {"source": {"entity_id": "sensor.health_google_health_time_asleep"}}})
    history_ha(ha, "sensor.health_google_health_time_asleep", "min", [("2026-10-14T07:10", 444)])
    run(engine.sync_sources(days=1))
    [e] = db.list_entries("u1", "2026-10-14", "2026-10-14")
    assert e["value_json"] == {"hours": 7.4, "quality": None} and e["source"] == "ha"


def test_source_is_validated(env):
    db, ha, clock, engine, med = env
    with pytest.raises(ValidationError):
        db.create_tracker("u1", {"kind": "factor", "name": "X", "config": {"mode": "count", "source": {"entity_id": "light.lounge"}}})
    with pytest.raises(ValidationError):
        db.create_tracker("u1", {"kind": "factor", "name": "X", "config": {"mode": "count",
                                 "source": {"entity_id": "sensor.x", "value": "sum"}}})


# ----- notifications inside the app -----

def test_inbox_shows_what_the_phone_shows_and_answers_it(env):
    db, ha, clock, engine, med = env
    c = med("Clonidine", dose="100", unit="mcg")
    schedule(engine, c["id"], times=["19:00"], amounts={"19:00": 0.5}, nag="once")
    clock.set("2026-10-14T19:00")
    run(engine.tick())
    [item] = engine.inbox("u1")
    assert item["title"] == "Time for Clonidine"
    assert "Clonidine ½ dose (50 mcg)" in item["message"]
    assert [a["verb"] for a in item["actions"]] == ["TAKEN", "SNOOZE", "SKIP"]
    assert item["actions"][2]["reason"] is True
    # looking doesn't send anything or change anything
    sent = len(ha.notifications())
    engine.inbox("u1")
    assert len(ha.notifications()) == sent
    rid = item["id"]
    run(engine.answer_from_app("u1", rid, "TAKEN", None))
    assert engine.inbox("u1") == []
    assert dose_rows(db, c["id"])[0]["status"] == "taken"
    assert ha.clears()[-1] == f"wbt-reminder-{rid}"  # gone from the phone too
    with pytest.raises(Exception):
        run(engine.answer_from_app("u2", rid, "TAKEN", None))


def test_inbox_includes_supply_warnings(env):
    db, ha, clock, engine, med = env
    supply_env(env, count=10)
    [item] = engine.inbox("u1")
    assert (item["kind"], item["title"]) == ("supply", "5 days left")


# ----- three good things -----

def good_things(db):
    return [t for t in db.list_trackers("u1") if t["kind"] == "gratitude"][0]


def test_good_thing_prompts_through_the_day(env):
    db, ha, clock, engine, med = env
    t = good_things(db)
    assert t["config"] == {"times": ["12:30", "15:30", "21:30"], "remind": False}
    clock.set("2026-10-14T12:31")
    run(engine.tick())
    assert ha.notifications() == []  # prompts are off until you turn them on
    db.update_tracker("u1", t["id"], {"config": {"times": ["12:30", "15:30", "21:30"], "remind": True}})
    run(engine.tick())
    [n] = ha.notifications()
    assert n["title"] == "One good thing" and n["message"] == "What's gone well so far today?"
    write, later = n["data"]["actions"]
    assert write["behavior"] == "textInput" and later["title"] == "Not now"
    rid = int(n["data"]["tag"].rsplit("-", 1)[1])
    run(engine.handle_event("mobile_app_notification_action", {"action": write["action"], "reply_text": "Lunch in the sun"}))
    [entry] = db.list_entries("u1", "2026-10-14", "2026-10-14")
    assert entry["note"] == "Lunch in the sun" and entry["value_num"] == 0 and entry["source"] == "notification"
    run(engine.answer_reminder(rid, "UNDO"))
    assert db.list_entries("u1", "2026-10-14", "2026-10-14") == []

    # not asked twice for the same time; the afternoon one comes at 3:30pm
    ha.reset()
    clock.set("2026-10-14T13:00")
    run(engine.tick())
    assert ha.notifications() == []
    clock.set("2026-10-14T15:30")
    run(engine.tick())
    [n] = ha.notifications()
    assert n["message"] == "What's one good thing from this afternoon?"

    # written in the app instead: the prompt goes away
    ha.reset()
    db.save_checkin("u1", "2026-10-14T15:35:00+11:00", [{"tracker_id": t["id"], "note": "A walk", "value_num": 1}])
    clock.set("2026-10-14T15:36")
    run(engine.tick())
    assert len(ha.clears()) == 1


def test_too_late_for_a_prompt(env):
    db, ha, clock, engine, med = env
    t = good_things(db)
    db.update_tracker("u1", t["id"], {"config": {"times": ["12:30"], "remind": True}})
    clock.set("2026-10-14T16:00")  # the app was off at lunchtime: don't ask hours later
    run(engine.tick())
    assert ha.notifications() == []


def test_delivery_status_says_what_happened(env):
    db, ha, clock, engine, med = env
    m = med("Vyvanse", dose=30, unit="mg")
    run(engine.save_schedule("u1", m["id"], True, {"times": ["06:30"]}))
    clock.set("2026-10-14T06:30")
    run(engine.tick())
    last = engine.delivery_status("u1")["last"]
    assert last["result"] == "sent" and last["title"].startswith("Time for") and last["detail"] == "mobile_app_tablet"
    engine.save_person("u1", {"devices": []})
    run(engine._notify("u1", {"title": "Test", "message": "x"}))
    assert engine.delivery_status("u1")["last"]["result"] == "nowhere"
    engine.save_person("u1", {"devices": ["mobile_app_s26u"], "paused_until": "2026-10-15T07:00:00+11:00"})
    run(engine._notify("u1", {"title": "Test", "message": "x"}))
    s = engine.delivery_status("u1")
    assert s["last"]["result"] == "paused" and s["paused_until"] == "2026-10-15T07:00:00+11:00"


# ----- "Taken at" from the dashboard card -----

def test_taken_at_records_when_it_was_really_taken(env):
    db, ha, clock, engine, med = env
    v, d = chain_env(env)
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    rid = dose_rows(db, v["id"])[0]["reminder_id"]
    # ticked off at 9:30, but it was taken at 7:05
    clock.set("2026-10-14T09:30")
    run(engine.answer_from_app("u1", rid, "TAKEN", None, "07:05"))
    run(engine.tick())
    dose = dose_rows(db, v["id"])[0]
    assert dose["status"] == "taken"
    with db.connect() as conn:
        logged = conn.execute("SELECT logged_at FROM entries WHERE id = ?", (dose["entry_id"],)).fetchone()[0]
    assert logged.startswith("2026-10-14T07:05")
    # Dex 7 hours after Vyvanse counts from 7:05, not from 9:30
    [dex] = dose_rows(db, d["id"])
    assert dex["local_time"] == "14:05"


def test_taken_at_rules(env):
    db, ha, clock, engine, med = env
    clock.set("2026-10-14T00:10")
    # a clock time that hasn't come yet today means last night
    assert engine.taken_time("23:50").astimezone(SYD).isoformat().startswith("2026-10-13T23:50")
    assert engine.taken_time("00:05").astimezone(SYD).isoformat().startswith("2026-10-14T00:05")
    with pytest.raises(ValidationError):
        engine.taken_time("25:00")
    with pytest.raises(ValidationError):
        engine.taken_time("2026-10-14T03:00:00+11:00")  # in the future
    with pytest.raises(ValidationError):
        engine.taken_time("2026-10-11T08:00:00+11:00")  # days ago


def test_skip_from_the_card_needs_no_reason(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["07:00"])
    clock.set("2026-10-14T07:00")
    run(engine.tick())
    run(engine.answer_from_app("u1", dose_rows(db, v["id"])[0]["reminder_id"], "SKIP", None))
    dose = dose_rows(db, v["id"])[0]
    assert (dose["status"], dose["reason"]) == ("skipped", None)


def todo_calls(ha):
    return [(svc, d) for (dom, svc, d) in ha.calls if dom == "todo"]


def test_refills_and_scripts_go_on_a_todo_list(env):
    """Added when a warning starts, moved when its date changes, ticked off when it's dealt with."""
    db, ha, clock, engine, med = env
    c = supply_env(env, count=10, repeats=0, pack=56, expires="2027-06-01", warn_script=14)
    run(engine.tick())
    assert todo_calls(ha) == []  # no list chosen yet
    engine.save_person("u1", {"todo_list": "todo.health"})
    ha.reset()
    run(engine.tick())
    calls = todo_calls(ha)
    assert ("add_item", {"entity_id": "todo.health", "item": "Refill Clonidine", "due_date": "2026-10-19",
                         "description": "10 tablets left, runs out 19 Oct. From Wellbeing."}) in calls
    with db.connect() as conn:
        conn.execute("UPDATE supply_todos SET added_at = '2026-10-01T00:00:00+11:00'")  # long enough ago
    # 10 left + no repeats at 2 a day: a new script by 19 Oct, inside the 14-day warning
    [script] = [d for (svc, d) in calls if d["item"].startswith("See your doctor")]
    assert script["item"] == "See your doctor for a new Clonidine script" and script["due_date"] == "2026-10-19"
    # once each
    ha.reset()
    run(engine.tick())
    assert todo_calls(ha) == []
    # closing the script reminder on the list (in Stimworld, say) keeps it off while it still stands
    ha.todo_items["todo.health"] = [{"summary": "Refill Clonidine", "uid": "r1", "status": "needs_action"}]
    run(engine.tick())
    with db.connect() as conn:
        assert conn.execute("SELECT dismissed FROM supply_todos WHERE kind = 'script'").fetchone()[0] == 1
    ha.todo_items.pop("todo.health")
    ha.reset()
    run(engine.tick())
    assert not [d for (svc, d) in todo_calls(ha) if d["item"].startswith("See your doctor")]
    # a refill clears the refill (ticked off); the script still stands, its date moves
    engine.refill("u1", c["id"], {"quantity": 16})
    ha.reset()
    run(engine.tick())
    calls = todo_calls(ha)
    assert ("update_item", {"entity_id": "todo.health", "item": "Refill Clonidine", "status": "completed"}) in calls
    assert not [d for (svc, d) in calls if d["item"].startswith("See your doctor")]  # closed: left alone
    # a new script clears it; it was closed, so there's nothing to tick off
    engine.refill("u1", c["id"], {"quantity": 56, "new_script": {"repeats": 5, "expires": "2027-10-01"}})
    ha.reset()
    run(engine.tick())
    assert not [d for (svc, d) in todo_calls(ha) if d["item"].startswith("See your doctor")]
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM supply_todos").fetchone()[0] == 0


def test_todo_list_must_be_a_todo_entity(env):
    db, ha, clock, engine, med = env
    with pytest.raises(ValidationError):
        engine.save_person("u1", {"todo_list": "light.kitchen"})
    assert engine.save_person("u1", {"todo_list": None})["todo_list"] is None


def test_doses_go_on_the_todo_list_and_ticking_off_logs_them(env):
    """Due doses go on the list; ticking one off there logs it as taken; skipping takes it off."""
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    d = med("Dex")
    schedule(engine, v["id"], times=["08:00"])
    schedule(engine, d["id"], times=["08:00"])
    engine.save_person("u1", {"todo_list": "todo.health"})
    clock.set("2026-10-14T08:00")
    ha.reset()
    run(engine.tick())
    adds = [d_ for (svc, d_) in todo_calls(ha) if svc == "add_item"]
    assert {"entity_id": "todo.health", "item": "Take Vyvanse (8am)", "due_datetime": "2026-10-14 08:00:00",
            "description": "From Wellbeing. Tick it off to log it as taken, or close it to skip it."} in adds
    assert len(adds) == 2
    # the list as Home Assistant has it: Stimworld ticks off Vyvanse
    ha.todo_items["todo.health"] = [{"summary": "Take Vyvanse (8am)", "uid": "a1", "status": "needs_action"},
                                    {"summary": "Take Dex (8am)", "uid": "b2", "status": "needs_action"},
                                    {"summary": "Take Vyvanse (8am)", "uid": "old", "status": "completed"}]
    ha.reset()
    run(engine.tick())
    assert todo_calls(ha) == []  # learned the ids, nothing else
    ha.todo_items["todo.health"][0]["status"] = "completed"
    run(engine.tick())
    assert dose_rows(db, v["id"])[0]["status"] == "taken"
    assert dose_rows(db, v["id"])[0]["resolved_by"] == "todo"
    assert ("update_item", {"entity_id": "todo.health", "item": "a1", "status": "completed"}) in todo_calls(ha)
    assert dose_rows(db, d["id"])[0]["status"] == "due"
    # skipping Dex in Wellbeing takes it off the list (it wasn't done)
    ha.reset()
    run(engine.answer_dose("u1", dose_rows(db, d["id"])[0]["id"], "skip"))
    run(engine.tick())
    assert ("remove_item", {"entity_id": "todo.health", "item": "b2"}) in todo_calls(ha)
    ha.reset()
    run(engine.tick())
    assert todo_calls(ha) == []


def test_doses_can_stay_off_the_todo_list(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    engine.save_person("u1", {"todo_list": "todo.health", "todo_doses": False})
    clock.set("2026-10-14T08:00")
    ha.reset()
    run(engine.tick())
    assert [svc for (svc, _) in todo_calls(ha) if svc == "add_item"] == []



def test_closing_a_dose_on_the_list_skips_it(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    engine.save_person("u1", {"todo_list": "todo.health"})
    clock.set("2026-10-14T08:00")
    run(engine.tick())
    ha.todo_items["todo.health"] = [{"summary": "Take Vyvanse (8am)", "uid": "a1", "status": "needs_action"}]
    run(engine.tick())
    ha.todo_items["todo.health"] = []  # closed in Stimworld
    ha.reset()
    run(engine.tick())
    assert dose_rows(db, v["id"])[0]["status"] == "skipped"
    assert todo_calls(ha) == []  # nothing to take off: it's gone already


def test_supply_date_gives_the_doctors_run_out_date_and_missed_doses(env):
    """From the supply date, the amount supplied and how many a day: when it should run out if
    every dose is taken, and how many weren't logged against it so far."""
    db, ha, clock, engine, med = env
    c = supply_env(env, last_refill="2026-10-01", supplied=30)
    for d in range(1, 14):  # 1-13 Oct: two a day, except one on 5 and 9 Oct
        n = 1 if d in (5, 9) else 2
        db.save_checkin("u1", f"2026-10-{d:02d}T08:00:00+11:00", [{"tracker_id": c["id"], "value_num": n}])
    sup = engine.get_supply("u1", c["id"])
    script = sup["status"]["script"]
    assert (script["runs_out"], script["runs_out_text"]) == ("2026-10-16", "16 Oct")
    assert (script["expected"], script["logged"], script["missed"], script["extra"]) == (26, 24, 2, 0)
    assert script["current"] and len(sup["supplies"]) == 1


def test_a_refill_starts_a_new_supply_and_keeps_the_last_one(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, last_refill="2026-09-14", supplied=60)
    db.save_checkin("u1", "2026-09-20T08:00:00+11:00", [{"tracker_id": c["id"], "value_num": 2}])
    r = engine.refill("u1", c["id"], {"quantity": 60, "day": "2026-10-13"})
    assert r["settings"]["last_refill"] == "2026-10-13" and r["settings"]["supplied"] == 60
    assert r["settings"]["history"] == [{"day": "2026-09-14", "quantity": 60}]
    now, before = r["supplies"]
    assert now["current"] and now["runs_out"] == "2026-11-12"
    # the earlier supply ran 14 Sep to 13 Oct: 29 days at 2 a day is 58 expected, only 2 logged
    assert (before["day"], before["until"], before["expected"], before["logged"], before["missed"]) == (
        "2026-09-14", "2026-10-13", 58, 2, 56)
    # Undo puts the earlier settings back, history and all
    back = engine.save_supply("u1", c["id"], r["previous"])
    assert back["settings"]["history"] == [] and len(back["supplies"]) == 1


def test_correcting_the_supply_date_is_not_a_new_supply(env):
    db, ha, clock, engine, med = env
    c = supply_env(env, last_refill="2026-10-05", supplied=30)
    r = engine.save_supply("u1", c["id"], {"last_refill": "2026-10-03"})
    assert r["settings"]["history"] == []
    r = engine.save_supply("u1", c["id"], {"last_refill": "2026-10-10", "supplied": 28})
    assert r["settings"]["history"] == [{"day": "2026-10-03", "quantity": 30}]


def test_prescribed_date_says_when_you_should_see_the_doctor(env):
    """Written 1 Oct with 2 repeats of 60 at 2 a day: three supplies last 90 days, so by the
    doctor's plan the next script is due 30 Dec, whatever your own supply says."""
    db, ha, clock, engine, med = env
    c = supply_env(env, pack=60, prescribed="2026-10-01", script_repeats=2, repeats=1)
    st = engine.get_supply("u1", c["id"])["status"]
    assert (st["plan_by"], st["plan_by_text"], st["prescribed_text"]) == ("2026-12-30", "30 Dec", "1 Oct")
    # the script ending first wins
    st = engine.save_supply("u1", c["id"], {"expires": "2026-12-01"})["status"]
    assert st["plan_by"] == "2026-12-01"
    # a refill from a new script starts a new plan
    r = engine.refill("u1", c["id"], {"quantity": 60, "day": "2026-10-14",
                                      "new_script": {"repeats": 5, "expires": "2027-10-01", "prescribed": "2026-10-12"}})
    assert (r["settings"]["prescribed"], r["settings"]["script_repeats"]) == ("2026-10-12", 5)
    assert r["status"]["plan_by"] == "2027-04-10"  # 6 supplies of 60 at 2 a day = 180 days
