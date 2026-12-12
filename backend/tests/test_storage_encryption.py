"""Health data is sealed before it is stored: nothing readable in the
database, values bound to their row, a wrong or missing key refused in plain
words, and an older plain-text file upgraded in place."""

import sqlite3

import pytest

from app.config import get_settings
from app.schemas import (
    Allergy,
    CareCheckin,
    ExtractedItem,
    HealthProfile,
    LabResult,
    MedListItem,
    NormalizedRecord,
    RecordKind,
    RxNormMatch,
    SourceType,
    SymptomReport,
    Visit,
)
from app.storage.crypto import KeyProblem, SealedValueError, generate_key
from app.storage.db import Database
from app.people import MAIN_ID, PeopleStore
from app.storage.med_list import MedListStore
from app.storage.store import RecordStore
from tests.dbtools import dump_text, execute

SECRETS = ["Eliquis", "apixaban", "1364430", "Mark_cardiology_2026.pdf",
           "Hemoglobin A1c", "2026-09-14", "keep this between us",
           # The symptom report, the visit, the between-visit check-in and the
           # health profile. These arrived after the sealing was written and
           # were stored in the clear until they were wired up; the checks
           # below are what keeps that from coming back.
           "chest tightness climbing stairs", "Dr Okonjo", "cardiology follow-up",
           "dizzy standing up since Tuesday", "penicillin", "whole-body rash",
           # Household names. Not "Me": two letters collide with base64 inside
           # sealed values, so checking for it would always "find" it.
           "Nadia Thornbury", "Ravi Thornbury"]


@pytest.fixture
def key(monkeypatch):
    """Sets DATA_KEY (and optionally previous keys) for the rest of the test."""
    def use(current: str, previous: str = "") -> None:
        monkeypatch.setenv("DATA_KEY", current)
        monkeypatch.setenv("DATA_KEY_PREVIOUS", previous)
        get_settings.cache_clear()
    yield use
    get_settings.cache_clear()


def _record() -> NormalizedRecord:
    return NormalizedRecord(
        kind=RecordKind.medicine,
        extracted=ExtractedItem(
            raw_text="Eliquis 5 mg twice daily", name_as_written="Eliquis", dosage="5 mg",
            frequency="twice daily", source_type=SourceType.printed_document,
            extraction_confidence=0.95, ambiguities=[],
        ),
        normalization=RxNormMatch(
            rxcui="1364430", canonical_name="apixaban 5 MG Oral Tablet [Eliquis]",
            ingredient_rxcui="1364430", ingredient_name="apixaban",
            match_score=100.0, normalization_confidence=1.0,
        ),
        overall_confidence=0.95, needs_review=False,
        source_filename="Mark_cardiology_2026.pdf",
    )


def _fill(target: str) -> None:
    records, med_list = RecordStore(target), MedListStore(target)
    records.save_all([_record()])
    records.save_labs([LabResult(name="Hemoglobin A1c", value="6.1", unit="%",
                                 collected_date="2026-09-14")])
    med_list.sync_from_records([_record()])
    item = med_list.list_items()[0]
    med_list.update_item(item.id, {"notes": "keep this between us"})
    med_list.add_symptom(SymptomReport(text="chest tightness climbing stairs"))
    med_list.add_visit(Visit(date="2026-11-30", clinician="Dr Okonjo",
                             note="cardiology follow-up"))
    med_list.add_checkin(CareCheckin(saw_someone=True,
                                     note="dizzy standing up since Tuesday"))
    med_list.save_profile(HealthProfile(
        allergies=[Allergy(substance="penicillin", reaction="whole-body rash")]))
    PeopleStore(target).create("Nadia Thornbury")


def test_nothing_readable_is_stored(tmp_path):
    target = str(tmp_path / "s.sqlite3")
    _fill(target)

    dump = dump_text(target)
    for secret in SECRETS:
        assert secret not in dump, secret
    assert "mc1." in dump  # sealed values are there

    # ...and it all reads back.
    assert MedListStore(target).list_items()[0].notes == "keep this between us"
    assert RecordStore(target).list_labs()[0].name == "Hemoglobin A1c"
    assert RecordStore(target).list_all()[0].source_filename == "Mark_cardiology_2026.pdf"


@pytest.mark.sqlite_only
def test_the_sqlite_file_itself_holds_no_plain_text(tmp_path):
    target = tmp_path / "s.sqlite3"
    _fill(str(target))
    raw = target.read_bytes()
    for secret in SECRETS:
        assert secret.encode() not in raw, secret


def test_same_medicine_is_still_matched_without_storing_its_name(tmp_path):
    target = str(tmp_path / "m.sqlite3")
    store = MedListStore(target)
    store.sync_from_records([_record()])
    assert store.sync_from_records([_record()]) == []  # recognised, not duplicated
    (match_key,) = execute(target, "SELECT match_key FROM list_items")[0]
    assert match_key.startswith("bi1.") and "1364430" not in match_key


def test_a_value_moved_to_another_row_fails_instead_of_showing(tmp_path):
    target = str(tmp_path / "x.sqlite3")
    store = MedListStore(target)
    a = store.add_item(MedListItem(kind=RecordKind.medicine, name="Warfarin"))
    b = store.add_item(MedListItem(kind=RecordKind.medicine, name="Aspirin"))
    (payload_a,) = execute(target, "SELECT payload FROM list_items WHERE id = ?", (a.id,))[0]
    execute(target, "UPDATE list_items SET payload = ? WHERE id = ?", (payload_a, b.id))

    with pytest.raises(SealedValueError):
        store.get_item(b.id)


def test_a_tampered_value_fails_its_integrity_check(tmp_path):
    target = str(tmp_path / "t.sqlite3")
    store = MedListStore(target)
    a = store.add_item(MedListItem(kind=RecordKind.medicine, name="Warfarin"))
    (payload,) = execute(target, "SELECT payload FROM list_items WHERE id = ?", (a.id,))[0]
    flipped = payload[:-2] + ("A" if payload[-2] != "A" else "B") + payload[-1]
    execute(target, "UPDATE list_items SET payload = ? WHERE id = ?", (flipped, a.id))

    with pytest.raises(SealedValueError):
        store.get_item(a.id)


def test_wrong_key_is_refused_by_name_before_anything_is_read(tmp_path, key):
    target = str(tmp_path / "k.sqlite3")
    key(generate_key())
    _fill(target)

    key(generate_key())
    with pytest.raises(KeyProblem, match="doesn't match this database"):
        MedListStore(target)


def test_missing_key_says_how_to_make_one(tmp_path, key, monkeypatch):
    key("")
    monkeypatch.delenv("DATA_KEY", raising=False)
    get_settings.cache_clear()
    with pytest.raises(KeyProblem, match="generate-key"):
        MedListStore(str(tmp_path / "n.sqlite3"))


def test_a_password_is_not_accepted_as_a_key(tmp_path, key):
    key("correct horse battery staple")
    with pytest.raises(KeyProblem, match="not a valid key"):
        MedListStore(str(tmp_path / "p.sqlite3"))


def test_key_can_be_read_from_a_file(tmp_path, key, monkeypatch):
    key_file = tmp_path / "data_key"
    key_file.write_text(generate_key() + "\n")
    monkeypatch.delenv("DATA_KEY", raising=False)
    monkeypatch.setenv("DATA_KEY_FILE", str(key_file))
    get_settings.cache_clear()
    target = str(tmp_path / "f.sqlite3")
    _fill(target)
    assert MedListStore(target).list_items()[0].name == "Eliquis"


def test_a_key_in_two_places_is_refused_rather_than_guessed(tmp_path, key, monkeypatch):
    key_file = tmp_path / "data_key"
    key_file.write_text(generate_key())
    key(generate_key())
    monkeypatch.setenv("DATA_KEY_FILE", str(key_file))
    get_settings.cache_clear()
    with pytest.raises(KeyProblem, match="Both DATA_KEY and DATA_KEY_FILE"):
        MedListStore(str(tmp_path / "b.sqlite3"))


def test_previous_key_still_opens_older_values(tmp_path, key):
    target = str(tmp_path / "r.sqlite3")
    old, new = generate_key(), generate_key()
    key(old)
    _fill(target)

    key(new, previous=old)
    store = MedListStore(target)
    assert store.list_items()[0].notes == "keep this between us"
    store.add_item(MedListItem(kind=RecordKind.supplement, name="Fish oil"))
    assert len(store.list_items()) == 2


# --- upgrading a plain-text (version 1) SQLite file ------------------------------

_V1_SCHEMA = """
CREATE TABLE records (id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_filename TEXT,
    overall_confidence REAL NOT NULL, needs_review INTEGER NOT NULL,
    created_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE labs (id TEXT PRIMARY KEY, name TEXT NOT NULL, collected_date TEXT,
    created_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE list_items (id TEXT PRIMARY KEY, status TEXT NOT NULL,
    match_key TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE list_history (id TEXT PRIMARY KEY, item_id TEXT NOT NULL,
    timestamp TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE baselines (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE auth_users (id TEXT PRIMARY KEY, username TEXT NOT NULL,
    password_hash TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE people (id TEXT PRIMARY KEY, name TEXT NOT NULL,
    created_at TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0);
"""


def make_v1_file(path) -> MedListItem:
    """A database exactly as the plain-text version of the app left it."""
    record = _record()
    lab = LabResult(name="Hemoglobin A1c", value="6.1", collected_date="2026-09-14")
    item = MedListItem(kind=RecordKind.medicine, name="Eliquis", canonical_name="apixaban",
                       rxcui="1364430", ingredient_rxcui="1364430",
                       notes="keep this between us")
    with sqlite3.connect(path) as conn:
        conn.executescript(_V1_SCHEMA)
        conn.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (record.id, "medicine", record.source_filename, 0.95, 0,
                      record.created_at.isoformat(), record.model_dump_json()))
        conn.execute("INSERT INTO labs VALUES (?, ?, ?, ?, ?)",
                     (lab.id, lab.name, lab.collected_date, lab.created_at.isoformat(),
                      lab.model_dump_json()))
        conn.execute("INSERT INTO list_items VALUES (?, ?, ?, ?)",
                     (item.id, "active", "medicine:ing:1364430", item.model_dump_json()))
        conn.execute("INSERT INTO auth_users VALUES ('u1', 'mark', 'scrypt$x', 't', 't')")
        conn.execute("INSERT INTO people VALUES ('main', 'Ravi Thornbury', 't', 0)")
    conn.close()
    return item


@pytest.mark.sqlite_only
def test_a_plain_text_file_is_sealed_in_place_on_first_open(tmp_path):
    path = tmp_path / "old.sqlite3"
    item = make_v1_file(path)
    assert b"keep this between us" in path.read_bytes()

    store = MedListStore(str(path))

    assert store.get_item(item.id).notes == "keep this between us"
    assert RecordStore(str(path)).list_labs()[0].name == "Hemoglobin A1c"
    raw = path.read_bytes()  # compacted: no leftover plain text in free pages
    for secret in SECRETS:
        assert secret.encode() not in raw, secret
    # The sign-in survives the upgrade untouched.
    assert execute(str(path), "SELECT username FROM auth_users") == [("mark",)]
    assert execute(str(path), "SELECT value FROM schema_meta WHERE name = 'schema_version'") == [("2",)]


@pytest.mark.sqlite_only
def test_a_household_name_is_sealed_by_the_upgrade_and_not_replaced(tmp_path):
    """A name already in the database is sealed where it sits. The registry
    seeds a "Me" row when it opens, which must not overwrite a real name."""
    path = tmp_path / "old.sqlite3"
    make_v1_file(path)
    assert b"Ravi Thornbury" in path.read_bytes()

    store = PeopleStore(str(path))

    assert store.get(MAIN_ID).name == "Ravi Thornbury"  # not replaced by "Me"
    (stored,) = execute(str(path), "SELECT name FROM people WHERE id = 'main'")[0]
    assert stored.startswith("mc1.")
    assert b"Ravi Thornbury" not in path.read_bytes()


@pytest.mark.sqlite_only
def test_after_the_upgrade_plain_text_is_no_longer_accepted(tmp_path):
    path = tmp_path / "old.sqlite3"
    item = make_v1_file(path)
    store = MedListStore(str(path))
    execute(str(path), "UPDATE list_items SET payload = ? WHERE id = ?",
            (item.model_dump_json(), item.id))
    with pytest.raises(SealedValueError, match="not encrypted"):
        store.get_item(item.id)


# --- Postgres transport ---------------------------------------------------------


@pytest.mark.postgres_only
def test_postgres_connection_reports_its_tls_state(tmp_path):
    import os

    db = Database(str(tmp_path / "tls.sqlite3"))  # routed to Postgres by conftest
    MedListStore(str(tmp_path / "tls.sqlite3"))
    encrypted = db.connection_is_encrypted()
    if os.environ.get("TEST_EXPECT_TLS") == "1":
        assert encrypted is True
    else:
        assert encrypted in (True, False)
