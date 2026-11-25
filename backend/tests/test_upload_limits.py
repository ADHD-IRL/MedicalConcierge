import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.config import get_settings
from app.main import app
from tests.conftest import sign_in


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "uploads.sqlite3"))
    get_settings.cache_clear()
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


def test_oversized_upload_rejected_with_friendly_413(client):
    blob = b"x" * (routes.MAX_UPLOAD_BYTES + 1)

    resp = client.post(
        "/api/ingest/medicine",
        files={"file": ("huge.jpg", blob, "image/jpeg")},
    )

    assert resp.status_code == 413
    detail = resp.json()["detail"]
    assert "limit is 30 MB" in detail


def test_unsupported_type_still_400(client):
    resp = client.post(
        "/api/ingest/medicine",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    assert resp.status_code == 400
    assert "Unsupported file type" in resp.json()["detail"]
