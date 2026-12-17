"""Medical: issues, things to bring up, visits, vaccinations and records."""


def test_a_quick_note_needs_only_a_name(matt):
    r = matt.post("/api/medical", {"kind": "ask", "title": "Ask about my left knee", "region": "knee-l"})
    assert r.status_code == 201, r.text
    item = r.json()
    assert (item["kind"], item["status"], item["region"], item["details"]) == ("ask", "open", "knee-l", {})
    assert matt.get("/api/medical").json() == [item]


def test_each_kind_keeps_its_own_details(matt):
    glasses = {"kind": "record", "title": "Glasses prescription", "region": "eye-r", "start_day": "2026-03-02",
               "who": "Optometrist", "details": {"template": "glasses",
                                                 "glasses": {"r_sph": "-1.25", "r_cyl": "-0.50", "r_axis": "180",
                                                             "l_sph": "-1.00", "pd": "63", "nonsense": "x"},
                                                 "reaction": "not for records"}}
    item = matt.post("/api/medical", glasses).json()
    assert item["details"] == {"template": "glasses",
                               "glasses": {"r_sph": "-1.25", "r_cyl": "-0.50", "r_axis": "180", "l_sph": "-1.00",
                                           "pd": "63"}}
    jab = matt.post("/api/medical", {"kind": "vaccination", "title": "Tetanus", "start_day": "2020-05-01",
                                     "due_day": "2030-05-01", "details": {"dose_no": "Booster"}}).json()
    assert jab["status"] is None and jab["due_day"] == "2030-05-01"


def test_issues_link_to_medications_and_asks_link_to_issues(matt):
    med = matt.post("/api/trackers", {"name": "Vyvanse", "kind": "medication", "config": {"dose": "50", "unit": "mg"}}).json()
    issue = matt.post("/api/medical", {"kind": "issue", "title": "ADHD", "region": "mind",
                                       "details": {"meds": [med["id"]]}}).json()
    assert issue["details"]["meds"] == [med["id"]] and issue["status"] == "active"
    ask = matt.post("/api/medical", {"kind": "ask", "title": "Afternoon crash", "who": "Psychiatrist",
                                     "details": {"about": issue["id"]}}).json()
    assert ask["details"]["about"] == issue["id"]
    assert matt.post("/api/medical", {"kind": "issue", "title": "x", "details": {"meds": [9999]}}).status_code == 422
    assert matt.post("/api/medical", {"kind": "ask", "title": "x", "details": {"about": ask["id"]}}).status_code == 422
    # removing the issue keeps the question, unlinked
    assert matt.delete(f"/api/medical/{issue['id']}").status_code == 200
    [left] = matt.get("/api/medical").json()
    assert left["id"] == ask["id"] and "about" not in left["details"]


def test_updating_marks_done_and_resolves(matt):
    ask = matt.post("/api/medical", {"kind": "ask", "title": "Blood test results"}).json()
    done = matt.put(f"/api/medical/{ask['id']}", {"status": "done", "details": {"answer": "All normal"}}).json()
    assert done["status"] == "done" and done["details"]["answer"] == "All normal" and done["title"] == "Blood test results"
    issue = matt.post("/api/medical", {"kind": "issue", "title": "Sprained ankle", "region": "foot-l",
                                       "start_day": "2026-11-01"}).json()
    r = matt.put(f"/api/medical/{issue['id']}", {"status": "resolved", "end_day": "2026-10-01"})
    assert r.status_code == 422  # ends before it started
    r = matt.put(f"/api/medical/{issue['id']}", {"status": "resolved", "end_day": "2026-12-01"}).json()
    assert (r["status"], r["end_day"]) == ("resolved", "2026-12-01")


def test_checks_what_it_is_given(matt):
    assert matt.post("/api/medical", {"kind": "rumour", "title": "x"}).status_code == 422
    assert matt.post("/api/medical", {"kind": "issue", "title": " "}).status_code == 422
    assert matt.post("/api/medical", {"kind": "issue", "title": "x", "region": "tail"}).status_code == 422
    assert matt.post("/api/medical", {"kind": "issue", "title": "x", "status": "done"}).status_code == 422
    assert matt.post("/api/medical", {"kind": "visit", "title": "GP", "start_day": "soon"}).status_code == 422


def test_only_you_can_see_your_medical_items(matt, kayla):
    item = matt.post("/api/medical", {"kind": "issue", "title": "Migraines", "region": "head"}).json()
    assert kayla.get("/api/medical").json() == []
    assert kayla.put(f"/api/medical/{item['id']}", {"title": "Mine now"}).status_code == 404
    assert kayla.delete(f"/api/medical/{item['id']}").status_code == 404
    assert matt.get("/api/medical").json()[0]["title"] == "Migraines"
