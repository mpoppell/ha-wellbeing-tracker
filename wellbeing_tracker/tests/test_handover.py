"""Handing over to Stimworld: Wellbeing stops reminding, answering and taking edits, and can take the log back."""

from fastapi.testclient import TestClient

from app.export import export_person, import_person
from app.main import create_app

from .conftest import make_settings, user_headers
from .test_engine import dose_rows, env, run, schedule, todo_calls  # noqa: F401  (env is a fixture)


def test_handing_over_stops_reminders(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    engine.handed_over = True
    clock.set("2026-10-14T08:05")
    ha.reset()
    run(engine.tick())
    # doses were planned when the schedule was saved; none is sent or made due
    assert ha.calls == [] and {d["status"] for d in dose_rows(db, v["id"])} == {"scheduled"}


def test_answers_from_the_phone_are_ignored_once_handed_over(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    clock.set("2026-10-14T08:00")
    run(engine.tick())
    with db.connect() as conn:
        rid = conn.execute("SELECT id FROM reminders ORDER BY id DESC").fetchone()[0]
    engine.handed_over = True
    run(engine.handle_event("mobile_app_notification_action", {"action": f"WELLBEING_TAKEN_{rid}"}))
    assert dose_rows(db, v["id"])[0]["status"] == "due"


def test_handing_over_clears_wellbeings_todo_items(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    engine.save_person("u1", {"todo_list": "todo.health"})
    clock.set("2026-10-14T08:00")
    run(engine.tick())
    ha.todo_items["todo.health"] = [{"summary": "Take Vyvanse (8am)", "uid": "a1", "status": "needs_action"}]
    run(engine.tick())  # learns the item's id
    ha.reset()
    run(engine.clear_todos())
    assert ("remove_item", {"entity_id": "todo.health", "item": "a1"}) in todo_calls(ha)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dose_todos").fetchone()[0] == 0


def app_and_clients(tmp_path):
    app = create_app(make_settings(tmp_path))
    token = (tmp_path / "integration_token").read_text()
    ingress = TestClient(app, client=("172.30.32.2", 1))
    core = TestClient(app, client=("172.30.32.1", 1), headers={"Authorization": f"Bearer {token}"})
    return app, ingress, core


def test_handover_needs_the_key(tmp_path):
    _, ingress, _ = app_and_clients(tmp_path)
    assert ingress.post("/api/integration/handover", json={"user_id": "u1"}).status_code == 401


def test_edits_are_refused_once_handed_over_and_the_screens_say_so(tmp_path):
    app, ingress, core = app_and_clients(tmp_path)
    h = user_headers("u1")
    ingress.get("/api/me", headers=h)
    out = core.post("/api/integration/handover", json={"user_id": "u1"}).json()
    assert out["handed_over"] is True and out["at"]
    r = ingress.post("/api/trackers", headers=h, json={"kind": "medication", "name": "Pill", "config": {}})
    assert r.status_code == 409 and r.json()["detail"] == "Your health log is in Stimworld now"
    assert core.post("/api/integration/log_dose", json={"user_id": "u1", "medication": "1"}).status_code == 409
    assert ingress.get("/api/me", headers=h).json()["handed_over"]["to"] == "Stimworld"
    # it lasts through a restart
    again = TestClient(create_app(make_settings(tmp_path)), client=("172.30.32.2", 1))
    assert again.get("/api/me", headers=h).json()["handed_over"]["to"] == "Stimworld"


def test_the_awake_switch_still_works_once_handed_over(tmp_path):
    app, ingress, core = app_and_clients(tmp_path)
    ingress.get("/api/me", headers=user_headers("u1"))
    core.post("/api/integration/handover", json={"user_id": "u1"})
    assert core.post("/api/integration/wake", json={"user_id": "u1"}).status_code == 200
    assert core.get("/api/integration/overview").status_code == 200


def test_taking_back_imports_stimworlds_log_and_starts_again(tmp_path):
    app, ingress, core = app_and_clients(tmp_path)
    for who in ("u1", "u2"):
        ingress.get("/api/me", headers=user_headers(who))
        ingress.post("/api/trackers", headers=user_headers(who), json={"kind": "medication", "name": f"Pill for {who}", "config": {}})
    data = core.get("/api/integration/export?user_id=u1").json()
    core.post("/api/integration/handover", json={"user_id": "u1"})
    # Stimworld added a medicine while it had the log
    data["tables"]["trackers"].append({**data["tables"]["trackers"][0], "id": 999, "name": "New from Stimworld", "key": "new_from_stimworld"})
    assert core.post("/api/integration/takeback", json={"user_id": "u1", "data": data}).json() == {"handed_over": False}
    names = [t["name"] for t in ingress.get("/api/trackers", headers=user_headers("u1")).json()]
    assert "New from Stimworld" in names
    assert "Pill for u2" in [t["name"] for t in ingress.get("/api/trackers", headers=user_headers("u2")).json()]
    assert ingress.post("/api/trackers", headers=user_headers("u1"), json={"kind": "medication", "name": "Again", "config": {}}).status_code == 201


def test_export_then_import_gives_the_same_log(env):
    db, ha, clock, engine, med = env
    v = med("Vyvanse")
    schedule(engine, v["id"], times=["08:00"])
    clock.set("2026-10-14T08:00")
    run(engine.tick())
    before = export_person(db, "u1")
    with db.connect() as conn:
        counts = import_person(conn, "u1", before)
    assert counts["trackers"] == len(before["tables"]["trackers"]) > 1
    after = export_person(db, "u1")
    assert after["tables"] == {**before["tables"], "dose_todos": [], "supply_todos": []}
