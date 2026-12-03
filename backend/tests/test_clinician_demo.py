import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app.clinician import demo, triage
from app.config import get_settings
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "home.sqlite3"))
    get_settings.cache_clear()
    demo._panel = None  # fresh demo per test
    yield sign_in(TestClient(app))
    demo._panel = None
    get_settings.cache_clear()


def _by_name(panel):
    return {p["name"]: p for p in panel["patients"]}


def test_panel_needs_sign_in(client):
    anon = TestClient(app)
    assert anon.get("/api/clinician/demo/panel").status_code == 401
    assert anon.get("/clinician.html", follow_redirects=False).status_code == 303


def test_triage_tiers_on_demo_residents(client):
    p = client.get("/api/clinician/demo/panel").json()
    rows = _by_name(p)
    tiers = [r["tier"] for r in p["patients"]]
    assert tiers == sorted(tiers, key=triage.TIERS.index)  # urgent first
    # ER visit + an NSAID from the ER on top of a blood thinner
    assert rows["Dorothy Hale"]["tier"] == "urgent"
    assert any("Blood thinner + NSAID" in r["text"] for r in rows["Dorothy Hale"]["reasons"])
    # penicillin allergy + amoxicillin from urgent care
    assert any("allergy match" in r["text"] for r in rows["Margaret Quinn"]["reasons"])
    # hospital stay with insulin started by the hospitalist
    assert any("High-risk" in r["text"] for r in rows["Harold Brooks"]["reasons"])
    assert rows["Walter Greene"]["tier"] == "urgent"  # dizziness 3 -> 8
    assert rows["Ruth Ellison"]["tier"] == "week"  # dermatologist cream
    assert rows["Mildred Shaw"]["tier"] == "visit"  # family-bought fish oil is not an outside prescriber
    assert rows["George Albright"]["tier"] == "visit"  # question to discuss
    assert rows["Lillian Park"]["tier"] == "stable"
    assert rows["Arthur Bell"]["never_reviewed"] and rows["Arthur Bell"]["tier"] == "week"
    assert rows["Agnes Whitfield"]["days_since_review"] >= 30


def test_dismiss_then_review_moves_to_stable(client):
    rows = _by_name(client.get("/api/clinician/demo/panel").json())
    rid = rows["Ruth Ellison"]["id"]
    d = client.get(f"/api/clinician/demo/patients/{rid}").json()
    assert d["since"]["outside_care"] and d["meds"]

    keys = list(d["since_actions"])
    for k in keys:
        d = client.post(f"/api/clinician/demo/patients/{rid}/action", json={"key": k, "action": "accepted"}).json()
    assert d["tier"] == "stable" and d["reasons"] == []

    # "ask patient" puts it back as an At-visit item, on the agenda
    d = client.post(f"/api/clinician/demo/patients/{rid}/action", json={"key": keys[0], "action": "ask"}).json()
    assert d["tier"] == "visit" and d["agenda"]

    d = client.post(f"/api/clinician/demo/patients/{rid}/reviewed").json()
    assert d["tier"] == "stable" and d["days_since_review"] == 0 and d["agenda"] == []
    assert d["since"]["meds"] == [] and d["since"]["new_findings"] == []


def test_bad_action_key_and_unknown_resident(client):
    rows = _by_name(client.get("/api/clinician/demo/panel").json())
    rid = rows["Lillian Park"]["id"]
    res = client.post(f"/api/clinician/demo/patients/{rid}/action", json={"key": "med:nope:added", "action": "ask"})
    assert res.status_code == 422
    assert client.get("/api/clinician/demo/patients/nope").status_code == 404


def test_reset_restores_demo(client):
    rows = _by_name(client.get("/api/clinician/demo/panel").json())
    client.post(f"/api/clinician/demo/patients/{rows['Dorothy Hale']['id']}/reviewed")
    assert client.post("/api/clinician/demo/reset").json()["ok"]
    rows = _by_name(client.get("/api/clinician/demo/panel").json())
    assert rows["Dorothy Hale"]["tier"] == "urgent"


def test_demo_does_not_touch_household_record(client):
    client.post("/api/clinician/demo/reset")
    client.get("/api/clinician/demo/panel")
    assert client.get("/api/list").json()["items"] == []
    assert client.get("/api/visits").json()["visits"] == []
