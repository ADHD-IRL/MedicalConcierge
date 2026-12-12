import sqlite3
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

from tests.conftest import sign_in

from app import backup
from app.config import get_settings
from app.interactions.allergy import allergy_findings
from app.main import app
from app.normalization.rxnorm_client import RxNormClient
from app.schemas import (
    Allergy,
    ExtractedItem,
    HealthProfile,
    NormalizedRecord,
    RecordKind,
    RxNormMatch,
)


def _pdf_text(pdf_bytes: bytes) -> str:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


def _record(name: str, ingredient: str | None = None) -> NormalizedRecord:
    return NormalizedRecord(
        kind=RecordKind.medicine,
        extracted=ExtractedItem(raw_text=name, name_as_written=name, extraction_confidence=0.95),
        normalization=RxNormMatch(canonical_name=name.lower(), ingredient_name=ingredient,
                                  normalization_confidence=1.0),
        overall_confidence=0.95,
    )


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p.sqlite3"))
    get_settings.cache_clear()

    async def fake_match(self, name, context=None):
        return RxNormMatch(rxcui="1", canonical_name=name.lower(), ingredient_name=name.lower(),
                           match_score=100.0, normalization_confidence=1.0)

    monkeypatch.setattr(RxNormClient, "find_best_match", fake_match)
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


# --- allergy check -------------------------------------------------------------


def test_class_allergy_matches_member_drug():
    profile = HealthProfile(allergies=[Allergy(substance="Penicillin", reaction="hives")])
    found = allergy_findings(profile, [_record("Amoxicillin 500 MG"), _record("Metformin")])
    assert len(found) == 1
    f = found[0]
    assert f.severity.value == "major" and f.category.value == "allergy"
    assert "cross-react" in f.explanation and "hives" in f.explanation


def test_direct_allergy_match_and_no_false_match():
    profile = HealthProfile(allergies=[Allergy(substance="Lisinopril")])
    assert len(allergy_findings(profile, [_record("lisinopril 10 MG")])) == 1
    assert allergy_findings(profile, [_record("Losartan")]) == []
    assert allergy_findings(HealthProfile(), [_record("Amoxicillin")]) == []


# --- profile API -----------------------------------------------------------------


def test_profile_round_trip_and_allergy_status(client):
    assert client.get("/api/profile").json()["allergy_status"] == "unknown"

    res = client.put("/api/profile", json={"no_known_allergies": True})
    assert res.json()["allergy_status"] == "none"

    body = {
        "full_name": "Test Person", "date_of_birth": "1950-02-03",
        "allergies": [{"substance": "Sulfa", "reaction": "rash"}],
        "no_known_allergies": True,  # contradicted by the listed allergy
        "conditions": [{"name": "Atrial fibrillation", "since": "2019"}],
        "emergency_contacts": [{"name": "Pat", "relationship": "daughter", "phone": "555-0101"}],
        "other_info": "Pacemaker",
    }
    data = client.put("/api/profile", json=body).json()
    assert data["allergy_status"] == "listed"
    assert data["profile"]["no_known_allergies"] is False
    assert client.get("/api/profile").json()["profile"]["conditions"][0]["name"] == "Atrial fibrillation"


def test_allergy_shows_up_in_findings(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Sulfamethoxazole"})
    client.put("/api/profile", json={"allergies": [{"substance": "sulfa drugs"}]})
    findings = client.get("/api/findings").json()["findings"]
    assert findings[0]["category"] == "allergy"


def test_clinician_pdf_front_sheet(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Metformin", "dosage": "500 mg",
                                         "frequency": "twice daily"})
    client.post("/api/symptoms", json={"text": "Tired in the afternoons"})

    text = _pdf_text(client.get("/api/export?format=pdf").content)
    assert "Patient summary for the clinician" in text
    assert "Not recorded - please ask the patient." in text  # allergies unknown
    assert "CURRENT MEDICINES & SUPPLEMENTS (1)" in text
    assert "CHANGES IN THE LAST 90 DAYS" in text and "Added: metformin" in text
    assert "Tired in the afternoons" in text
    # detail pages still follow
    assert "Medication & Supplement Summary" in text

    client.put("/api/profile", json={"full_name": "Test Person",
                                     "allergies": [{"substance": "Codeine", "reaction": "vomiting"}]})
    text = _pdf_text(client.get("/api/export?format=pdf").content)
    assert "Test Person" in text and "Codeine - vomiting" in text


def test_emergency_card_pdf(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin", "dosage": "5 mg"})
    client.put("/api/profile", json={
        "full_name": "Test Person", "no_known_allergies": True,
        "emergency_contacts": [{"name": "Pat", "phone": "555-0101"}],
    })
    res = client.get("/api/export?format=card")
    assert res.headers["content-type"] == "application/pdf"
    text = _pdf_text(res.content)
    assert "MEDICAL INFORMATION" in text and "Test Person" in text
    assert "No known allergies" in text and "Pat" in text and "555-0101" in text
    assert "warfarin" in text.lower()


def test_card_page_is_served_without_data(client):
    # The shell is public (so it opens offline / signed out); its data is not.
    anon = TestClient(app)
    assert anon.get("/card.html").status_code == 200
    assert anon.get("/api/profile").status_code == 401


def test_reset_archives_profile(client):
    client.put("/api/profile", json={"allergies": [{"substance": "Latex"}]})
    text = _pdf_text(client.post("/api/reset").content)
    assert "HEALTH PROFILE" in text and "Latex" in text
    assert client.get("/api/profile").json()["allergy_status"] == "unknown"


# --- backups ---------------------------------------------------------------------


@pytest.fixture
def backup_env(tmp_path, monkeypatch):
    db = tmp_path / "live.sqlite3"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE t (v TEXT)")
        c.execute("INSERT INTO t VALUES ('hello')")
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("BACKUP_KEY", backup.new_key())
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setenv("BACKUP_KEEP", "2")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_backup_round_trip_encrypted_and_pruned(backup_env):
    paths = [backup.run_backup() for _ in range(3)]
    kept = backup.list_backups()
    assert len(kept) <= 2 and paths[-1] in kept

    blob = paths[-1].read_bytes()
    assert blob.startswith(backup.MAGIC2) and b"hello" not in blob and b"SQLite" not in blob

    out = backup_env / "restored"
    written = backup.restore(paths[-1], out)
    assert (out / "main.sqlite3") in written
    with sqlite3.connect(out / "main.sqlite3") as c:
        assert c.execute("SELECT v FROM t").fetchone()[0] == "hello"

    with pytest.raises(backup.BackupError):
        backup.restore(paths[-1], backup_env / "other", key=backup.new_key())
    with pytest.raises(backup.BackupError):
        backup.restore(paths[-1], out)  # refuses to overwrite

    st = backup.status()
    assert st.configured and st.count == len(kept) and st.last_at is not None


def test_backup_includes_every_person(backup_env):
    from app import people

    person = people.PeopleStore().create("Second person")
    path = Path(people.db_path_for(person.id))
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE t (v TEXT)")
        c.execute("INSERT INTO t VALUES ('second')")
    out = backup_env / "restored"
    backup.restore(backup.run_backup(), out)
    with sqlite3.connect(out / "people" / f"{person.id}.sqlite3") as c:
        assert c.execute("SELECT v FROM t").fetchone()[0] == "second"


def test_old_single_file_backup_still_restores(backup_env):
    old = backup_env / "old.mcbak"
    old.write_bytes(backup.encrypt(backup._snapshot(str(backup_env / "live.sqlite3")), backup._key()))
    out = backup_env / "old-restored.sqlite3"
    backup.restore(old, out)
    with sqlite3.connect(out) as c:
        assert c.execute("SELECT v FROM t").fetchone()[0] == "hello"


def test_backup_refuses_on_postgres_and_says_why(backup_env, monkeypatch):
    """These backups snapshot the SQLite file. With the record in Postgres
    that file is whatever was left behind by the move, so a backup of it
    would look successful and hold nothing current. The stale file is still
    there in the documented upgrade path, so this has to refuse."""
    assert backup.run_backup()  # works before, on SQLite
    monkeypatch.setenv("DATABASE_URL", "postgresql://medconcierge@db:5432/medconcierge")
    get_settings.cache_clear()

    assert backup.unsupported_reason() is not None
    assert "pg_dump" in backup.unsupported_reason()

    with pytest.raises(backup.BackupError, match="pg_dump"):
        backup.run_backup()

    # A key is set, so only the database makes this unsupported.
    assert not backup.configured()
    st = backup.status()
    assert st.unsupported and "pg_dump" in st.unsupported
    # Files from before the move must not read as current backups.
    assert st.count == 0 and st.last_at is None


def test_backup_status_api_reports_that_it_does_not_apply(backup_env, monkeypatch):
    """The endpoint's own output, called directly: standing the app up would
    make it dial the Postgres host in the URL, which is the point of the
    test, not a server to connect to."""
    from app.api.routes import backup_status

    assert backup_status()["unsupported"] is None  # on SQLite
    monkeypatch.setenv("DATABASE_URL", "postgresql://medconcierge@db:5432/medconcierge")
    get_settings.cache_clear()

    body = backup_status()
    assert body["configured"] is False
    assert body["unsupported"] and "pg_dump" in body["unsupported"]


def test_backup_needs_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "")
    get_settings.cache_clear()
    try:
        assert not backup.configured()
        with pytest.raises(backup.BackupError):
            backup.run_backup(Path(tmp_path))
    finally:
        get_settings.cache_clear()
