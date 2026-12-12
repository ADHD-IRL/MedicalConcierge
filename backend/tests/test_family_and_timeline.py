import fitz
import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app import people
from app.config import get_settings
from app.main import app
from app.normalization.rxnorm_client import RxNormClient
from app.schemas import RxNormMatch


def _pdf_text(pdf_bytes: bytes) -> str:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "home.sqlite3"))
    get_settings.cache_clear()

    async def fake_match(self, name, context=None):
        return RxNormMatch(rxcui="1", canonical_name=name.lower(), ingredient_name=name.lower(),
                           match_score=100.0, normalization_confidence=1.0)

    monkeypatch.setattr(RxNormClient, "find_best_match", fake_match)
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


# --- family profiles -------------------------------------------------------------


def test_first_person_is_the_existing_record(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Metformin"})
    data = client.get("/api/people").json()
    assert [p["id"] for p in data["people"]] == ["main"] and data["active"] == "main"
    assert len(client.get("/api/list").json()["items"]) == 1


def test_each_person_has_a_separate_record(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Metformin"})
    client.put("/api/profile", json={"allergies": [{"substance": "Penicillin"}]})

    data = client.post("/api/people", json={"name": "Mom"}).json()
    mom = next(p for p in data["people"] if p["name"] == "Mom")
    assert data["active"] == mom["id"]

    # The new person starts empty and gets their own entries.
    assert client.get("/api/list").json()["items"] == []
    assert client.get("/api/profile").json()["allergy_status"] == "unknown"
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    client.post("/api/symptoms", json={"name": "Dizziness", "severity": 6})

    # Switching back shows only the first person's record.
    client.post("/api/people/main/select")
    names = [i["name"] for i in client.get("/api/list").json()["items"]]
    assert names == ["Metformin"]
    assert client.get("/api/symptoms").json()["symptoms"] == []
    assert client.get("/api/profile").json()["allergy_status"] == "listed"

    client.post(f"/api/people/{mom['id']}/select")
    assert [i["name"] for i in client.get("/api/list").json()["items"]] == ["Warfarin"]
    assert "Dizziness" in _pdf_text(client.get("/api/export?format=pdf").content)


def test_rename_and_unknown_person(client):
    pid = client.post("/api/people", json={"name": "Dad"}).json()["active"]
    client.patch(f"/api/people/{pid}", json={"name": "Father"})
    assert any(p["name"] == "Father" for p in client.get("/api/people").json()["people"])
    assert client.post("/api/people/ffffffffffff/select").status_code == 404
    assert client.post("/api/people/..%2Fx/select").status_code in (404, 405)


def test_bogus_person_cookie_falls_back_to_main(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Metformin"})
    client.cookies.set(people.COOKIE, "not-a-person")
    assert client.get("/api/people").json()["active"] == "main"
    assert len(client.get("/api/list").json()["items"]) == 1


def test_reset_only_clears_the_active_person(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Metformin"})
    client.post("/api/people", json={"name": "Mom"})
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    client.post("/api/reset")
    assert client.get("/api/list").json()["items"] == []
    client.post("/api/people/main/select")
    assert len(client.get("/api/list").json()["items"]) == 1


# --- symptom timeline ------------------------------------------------------------


def test_symptom_with_name_severity_and_onset(client):
    res = client.post("/api/symptoms", json={"name": "Fatigue", "severity": 4, "onset": "2026-11-01",
                                             "text": "Worse after lunch"})
    s = res.json()["symptom"]
    assert (s["name"], s["severity"], s["onset"]) == ("Fatigue", 4, "2026-11-01")
    # A quick check-in: name + severity, no text.
    assert client.post("/api/symptoms", json={"name": "Fatigue", "severity": 7}).status_code == 200
    assert client.post("/api/symptoms", json={"severity": 3}).status_code == 422
    assert client.post("/api/symptoms", json={"name": "Fatigue", "severity": 11}).status_code == 422

    text = _pdf_text(client.get("/api/export?format=pdf").content)
    assert "Fatigue 4 -> 7/10 (worse)" in text
    assert "started 2026-11-01" in text and "Worse after lunch" in text


def test_panel_uses_existing_symptom_instead_of_duplicating(client, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    get_settings.cache_clear()

    async def boom(*args, **kwargs):
        raise RuntimeError("no model in tests")

    monkeypatch.setattr("app.panel.engine.run_panel", boom)
    sid = client.post("/api/symptoms", json={"name": "Fatigue", "severity": 5}).json()["symptom"]["id"]
    client.post("/api/panel", json={"note": "Fatigue 5/10", "symptom_id": sid})
    assert len(client.get("/api/symptoms").json()["symptoms"]) == 1
