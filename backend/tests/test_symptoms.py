import fitz
import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app.config import get_settings
from app.main import app


def _pdf_text(pdf_bytes: bytes) -> str:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "sym.sqlite3"))
    get_settings.cache_clear()
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


def test_symptom_is_saved_listed_and_in_clinician_pdf(client):
    res = client.post("/api/symptoms", json={"text": "  Bruising more easily since March  "})
    assert res.status_code == 200
    saved = res.json()["symptom"]
    assert saved["text"] == "Bruising more easily since March"

    listed = client.get("/api/symptoms").json()["symptoms"]
    assert [s["id"] for s in listed] == [saved["id"]]

    pdf = client.get("/api/export?format=pdf")
    text = _pdf_text(pdf.content)
    assert "SYMPTOMS THE PATIENT REPORTED" in text
    assert "Bruising more easily since March" in text

    assert any(s["id"] == saved["id"] for s in client.get("/api/export?format=json").json()["symptoms"])


def test_pdf_has_no_symptom_section_when_none(client):
    text = _pdf_text(client.get("/api/export?format=pdf").content)
    assert "SYMPTOMS THE PATIENT REPORTED" not in text


def test_blank_symptom_rejected(client):
    assert client.post("/api/symptoms", json={"text": "   "}).status_code == 422
    assert client.post("/api/symptoms", json={"text": ""}).status_code == 422


def test_delete_symptom(client):
    sid = client.post("/api/symptoms", json={"text": "Dizzy on standing"}).json()["symptom"]["id"]
    assert client.delete(f"/api/symptoms/{sid}").status_code == 200
    assert client.get("/api/symptoms").json()["symptoms"] == []
    assert client.delete(f"/api/symptoms/{sid}").status_code == 404


def test_panel_note_is_saved_even_if_panel_cannot_run(client, monkeypatch):
    # With no API key the run fails inside the stream; the symptom must still be kept.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ENABLE_PANEL", "true")
    get_settings.cache_clear()

    async def boom(*args, **kwargs):
        raise RuntimeError("no model in tests")

    monkeypatch.setattr("app.panel.engine.run_panel", boom)
    res = client.post("/api/panel", json={"note": "Exhausted since the new prescription"})
    assert res.status_code == 200
    assert "no model in tests" in res.text

    texts = [s["text"] for s in client.get("/api/symptoms").json()["symptoms"]]
    assert texts == ["Exhausted since the new prescription"]


def test_reset_archives_then_clears_symptoms(client):
    client.post("/api/symptoms", json={"text": "Night sweats"})
    archive = _pdf_text(client.post("/api/reset").content)
    assert "SYMPTOMS REPORTED" in archive and "Night sweats" in archive
    assert client.get("/api/symptoms").json()["symptoms"] == []
