from datetime import date, datetime, timedelta

import fitz
import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app import between_visits as bv
from app.config import get_settings
from app.main import app
from app.normalization.rxnorm_client import RxNormClient
from app.schemas import CareCheckin, HealthProfile, MedListItem, OutsideCareKind, RecordKind, RxNormMatch


def _pdf_text(pdf_bytes: bytes) -> str:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "home.sqlite3"))
    get_settings.cache_clear()

    async def fake_match(self, name, context=None):
        return RxNormMatch(canonical_name=name.lower(), ingredient_name=name.lower(),
                           match_score=100.0, normalization_confidence=1.0)

    monkeypatch.setattr(RxNormClient, "find_best_match", fake_match)
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


def _add(client, name, **extra):
    return client.post("/api/list/items", json={"kind": "medicine", "name": name, **extra}).json()


# --- prescriber matching ---------------------------------------------------------


def test_same_clinician_ignores_titles_and_order():
    assert bv.same_clinician("Dr. John Smith", "Smith, John MD")
    assert bv.same_clinician("John Smith, MD", "dr smith")
    assert not bv.same_clinician("Dr. John Smith", "Dr. John Patel")
    assert not bv.same_clinician(None, "Dr. Smith")


def test_outside_reason_rules():
    profile = HealthProfile(primary_clinician="Dr. Ana Smith", pharmacy="Main St Drugs")
    own = MedListItem(kind=RecordKind.medicine, name="Metformin", prescriber="A. Smith MD")
    other = MedListItem(kind=RecordKind.medicine, name="Ibuprofen", prescriber="Dr. Lee")
    pharmacy = MedListItem(kind=RecordKind.medicine, name="Statin", prescriber="CVS Pharmacy")
    er = MedListItem(kind=RecordKind.medicine, name="Cephalexin", prescriber="City Hospital ED")
    usual = bv.usual_prescriber(profile, [own], {})
    assert bv.outside_reason(own, {}, profile, usual) is None
    assert bv.outside_reason(other, {}, profile, usual) == "prescribed by Dr. Lee"
    assert bv.outside_reason(pharmacy, {}, profile, usual) is None
    assert "hospital" in bv.outside_reason(er, {}, profile, usual)
    # A document that only says "provider" names nobody: not evidence of outside care.
    er_tablet = MedListItem(kind=RecordKind.medicine, name="Bupropion ER", prescriber="Dr. Smith")
    assert bv.outside_reason(er_tablet, {}, profile, usual) is None
    vague = MedListItem(kind=RecordKind.medicine, name="Meclizine", prescriber="provider")
    assert bv.outside_reason(vague, {}, profile, usual) is None


def test_checkin_due_rules():
    now = datetime(2026, 12, 1)
    assert not bv.checkin_due([], None, has_data=False, now=now)
    assert bv.checkin_due([], None, has_data=True, now=now)
    recent = CareCheckin(saw_someone=False, created_at=now - timedelta(days=5))
    assert not bv.checkin_due([recent], None, has_data=True, now=now)
    old = CareCheckin(saw_someone=False, created_at=now - timedelta(days=40))
    assert bv.checkin_due([old], None, has_data=True, now=now)


# --- API ---------------------------------------------------------------------------


def test_monthly_checkin_no_and_yes(client):
    _add(client, "Metformin")
    s = client.get("/api/since-visit").json()
    assert s["visit"] is None and s["fallback_days"] == 30 and s["checkin"]["due"]

    assert client.post("/api/checkins", json={"saw_someone": False}).status_code == 200
    s = client.get("/api/since-visit").json()
    assert not s["checkin"]["due"] and s["outside_care"] == [] and s["checkin"]["last_saw_someone"] is False

    bad = client.post("/api/checkins", json={"saw_someone": False, "kinds": ["er"]})
    assert bad.status_code == 422

    client.post("/api/checkins", json={"saw_someone": True, "kinds": ["er"], "when": "2026-11-14",
                                       "where": "City Hospital", "note": "chest pain, sent home"})
    s = client.get("/api/since-visit").json()
    assert s["outside_care"][0]["label"] == "ER visit - City Hospital"
    assert s["chips"][0] == {"text": "ER visit 11/14", "level": "urgent"}


def test_visit_snapshot_then_outside_prescriber(client):
    client.put("/api/profile", json={"primary_clinician": "Dr. Ana Smith"})
    _add(client, "Warfarin", prescriber="Dr. Smith")
    v = client.post("/api/visits", json={}).json()["visit"]
    assert v["date"] == date.today().isoformat() and v["clinician"] == "Dr. Ana Smith"
    assert v["baseline_id"]

    s = client.get("/api/since-visit").json()
    assert s["visit"]["id"] == v["id"] and s["meds"] == [] and s["new_findings"] == []
    assert not s["checkin"]["due"]  # just saw the doctor

    _add(client, "Ibuprofen", prescriber="Dr. Lee (urgent care)")
    s = client.get("/api/since-visit").json()
    [m] = s["meds"]
    assert m["change"] == "added" and m["outside"]
    texts = [c["text"] for c in s["chips"]]
    assert "+1 med" in texts
    assert any(t.startswith("New prescriber") or t.startswith("Medicine from outside") for t in texts)
    # Warfarin + an NSAID is a known interaction: it is new since the visit
    # and involves the outside medicine.
    assert s["new_findings"] and s["new_findings"][0]["involves_outside"]

    text = _pdf_text(client.get("/api/export?format=pdf").content)
    assert "SINCE THE LAST VISIT" in text and "OUTSIDE" in text
    assert "Outside prescriber" in text  # flag column on the current list


def test_findings_present_at_visit_are_not_new(client):
    _add(client, "Warfarin")
    _add(client, "Ibuprofen")
    assert client.get("/api/findings").json()["findings"]
    client.post("/api/visits", json={"clinician": "Dr. Smith"})
    assert client.get("/api/since-visit").json()["new_findings"] == []


def test_symptom_change_since_visit(client):
    client.post("/api/symptoms", json={"name": "Fatigue", "severity": 4})
    client.post("/api/visits", json={})
    client.post("/api/symptoms", json={"name": "Fatigue", "severity": 8})
    s = client.get("/api/since-visit").json()
    assert s["symptoms"][0]["from"] == 4 and s["symptoms"][0]["to"] == 8
    assert {"text": "Fatigue 4→8", "level": "urgent"} in s["chips"]


def test_visit_validation_and_delete(client):
    future = (date.today() + timedelta(days=2)).isoformat()
    assert client.post("/api/visits", json={"date": future}).status_code == 422
    v = client.post("/api/visits", json={"date": "2026-11-01", "note": "routine"}).json()["visit"]
    assert client.get("/api/visits").json()["visits"][0]["note"] == "routine"
    assert client.delete(f"/api/visits/{v['id']}").status_code == 200
    assert client.delete(f"/api/visits/{v['id']}").status_code == 404


def test_prescriber_is_editable(client):
    item = _add(client, "Lisinopril")
    res = client.patch(f"/api/list/items/{item['id']}", json={"prescriber": "Dr. Patel"})
    assert res.json()["prescriber"] == "Dr. Patel"
    hist = client.get(f"/api/list/history?item_id={item['id']}").json()["events"]
    assert "prescriber" in hist[0]["detail"]


def test_reset_clears_visits_and_checkins(client):
    _add(client, "Metformin")
    client.post("/api/visits", json={})
    client.post("/api/checkins", json={"saw_someone": False})
    client.post("/api/reset")
    assert client.get("/api/visits").json()["visits"] == []
    assert client.get("/api/checkins").json()["checkins"] == []


def test_pages_are_revalidated(client):
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/card.html").headers["cache-control"] == "no-cache"
