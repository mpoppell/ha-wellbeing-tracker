"""The key-protected export of one person's data, for the one-time move into Stimworld."""

from fastapi.testclient import TestClient

from app.main import create_app

from .conftest import make_settings, user_headers


def setup(tmp_path):
    app = create_app(make_settings(tmp_path))
    token = (tmp_path / "integration_token").read_text()
    return TestClient(app, client=("172.30.32.2", 1)), TestClient(app, client=("172.30.32.1", 1)), {"Authorization": f"Bearer {token}"}


def two_people(ingress):
    for who in ("u1", "u2"):
        h = user_headers(who)
        ingress.get("/api/me", headers=h)
        ingress.post("/api/trackers", headers=h, json={"kind": "medication", "name": f"Pill for {who}", "config": {"dose": 1, "unit": "tablet"}})


def test_the_export_needs_the_key(tmp_path):
    ingress, core, _ = setup(tmp_path)
    assert core.get("/api/integration/export?user_id=u1").status_code == 401
    assert ingress.get("/api/integration/export?user_id=u1", headers=user_headers("u1")).status_code == 401


def test_the_export_holds_one_persons_rows_and_the_schema(tmp_path):
    ingress, core, auth = setup(tmp_path)
    two_people(ingress)
    out = core.get("/api/integration/export?user_id=u1", headers=auth).json()
    assert out["user_version"] >= 20
    assert "CREATE TABLE trackers" in "\n".join(out["schema"])
    assert [u["id"] for u in out["tables"]["users"]] == ["u1"]
    names = [t["name"] for t in out["tables"]["trackers"]]
    assert "Pill for u1" in names and "Pill for u2" not in names
    assert all(r.get("user_id", "u1") == "u1" for rows in out["tables"].values() for r in rows)
    assert "sqlite_sequence" not in out["tables"]


def test_an_unknown_person_is_refused(tmp_path):
    _, core, auth = setup(tmp_path)
    assert core.get("/api/integration/export?user_id=nobody", headers=auth).status_code == 404
