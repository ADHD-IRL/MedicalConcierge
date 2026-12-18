"""'What is this for': a reason, in the person's own words, kept with each medicine."""

import fitz
import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app.assistant import retrieval
from app.config import get_settings
from app.main import app
from app.normalization.rxnorm_client import RxNormClient
from app.panel.prompts import regimen_brief
from app.schemas import MedListItem, RecordKind, RxNormMatch


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "purpose.sqlite3"))
    get_settings.cache_clear()

    async def fake_match(self, name):
        return RxNormMatch(match_score=0.0, normalization_confidence=0.0)

    monkeypatch.setattr(RxNormClient, "find_best_match", fake_match)
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


def _pdf_text(pdf_bytes: bytes) -> str:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


def _add(client, **extra):
    r = client.post("/api/list/items", json={"kind": "medicine", "name": "Lisinopril", **extra})
    assert r.status_code == 200
    return r.json()


def test_purpose_saved_on_add_and_trimmed(client):
    item = _add(client, purpose="  blood pressure  ")
    assert item["purpose"] == "blood pressure"
    listed = client.get("/api/list").json()["items"]
    assert listed[0]["purpose"] == "blood pressure"


def test_blank_purpose_on_add_is_stored_as_none(client):
    assert _add(client, purpose="   ")["purpose"] is None
    assert _add(client)["purpose"] is None


def test_purpose_edit_is_logged_and_can_be_cleared(client):
    item = _add(client)
    r = client.patch(f"/api/list/items/{item['id']}", json={"purpose": "blood pressure"})
    assert r.json()["purpose"] == "blood pressure"

    events = client.get(f"/api/list/history?item_id={item['id']}").json()["events"]
    assert any("purpose" in e["detail"] and "blood pressure" in e["detail"] for e in events)

    # The page sends an empty string when the box is cleared.
    r = client.patch(f"/api/list/items/{item['id']}", json={"purpose": ""})
    assert r.json()["purpose"] is None


def test_other_edits_leave_purpose_alone(client):
    item = _add(client, purpose="blood pressure")
    r = client.patch(f"/api/list/items/{item['id']}", json={"dosage": "10 mg"})
    assert r.json()["purpose"] == "blood pressure"


def test_purpose_too_long_is_refused(client):
    r = client.post("/api/list/items", json={"kind": "medicine", "name": "X", "purpose": "a" * 161})
    assert r.status_code == 422


def test_items_saved_before_the_field_existed_still_load():
    old = MedListItem.model_validate_json('{"kind": "medicine", "name": "Old"}')
    assert old.purpose is None


def test_purpose_in_the_clinician_pdf(client):
    _add(client, dosage="10 mg", frequency="daily", purpose="blood pressure")
    text = _pdf_text(client.get("/api/export?format=pdf").content)
    # a column in the front sheet's medicines table
    start = text.index("CURRENT MEDICINES & SUPPLEMENTS (1)")
    table = text[start:start + 400]
    assert "How often" in table and "blood pressure" in table


def test_purpose_reaches_the_assistant_and_panel():
    item = MedListItem(kind=RecordKind.medicine, name="Lisinopril", purpose="blood pressure")
    digest = retrieval.build_digest([item], [], [], [], [])
    assert "taken for (per the person): blood pressure" in digest
    brief = regimen_brief([item], [], [], "")
    assert "taken for (per the person): blood pressure" in brief
