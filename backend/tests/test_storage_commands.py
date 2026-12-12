"""`python -m app.storage`: keys, status, copying an old database in, and
key rotation."""

import pytest
from fastapi.testclient import TestClient

from app.auth.store import AuthStore
from app.config import get_settings
from app.main import app
from app.storage import db as db_module
from app.storage.__main__ import KEY_CREATED, main
from app.storage.crypto import KeyProblem, generate_key, parse_key
from app.storage.maintenance import MigrationRefused, migrate, prepare_storage, rotate_key
from app.storage.med_list import MedListStore
from app.storage.store import RecordStore
from tests.dbtools import dump_text, execute
from tests.test_storage_encryption import SECRETS, _fill, make_v1_file


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fresh configured database at DB_PATH, and a way to change keys."""
    target = str(tmp_path / "app.sqlite3")
    monkeypatch.setenv("DB_PATH", target)
    get_settings.cache_clear()

    def keys(current: str, previous: str = "") -> None:
        monkeypatch.setenv("DATA_KEY", current)
        monkeypatch.setenv("DATA_KEY_PREVIOUS", previous)
        get_settings.cache_clear()

    yield target, keys
    get_settings.cache_clear()


def test_generate_key_prints_a_usable_key(capsys):
    assert main(["generate-key"]) == 0
    assert len(parse_key(capsys.readouterr().out.strip())) == 32


def test_ensure_key_adds_one_only_when_missing(tmp_path, monkeypatch, capsys):
    """Creating a key exits 10, not 0: losing it loses every record, so the
    launcher has to be able to tell that this was the run that made one and
    stop for it to be read. A run that changes nothing stays quiet at 0."""
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY=sk-ant-x")
    monkeypatch.delenv("DATA_KEY", raising=False)
    get_settings.cache_clear()
    try:
        assert main(["ensure-key", "--env-file", str(env_file)]) == KEY_CREATED
        lines = env_file.read_text().splitlines()
        assert lines[0] == "ANTHROPIC_API_KEY=sk-ant-x"
        assert parse_key(lines[1].split("=", 1)[1])

        said = capsys.readouterr().out
        assert "NOTHING can be read back" in said and "DATA_KEY=" in said
        assert str(env_file) in said          # says which file to go and copy
        assert lines[1].split("=", 1)[1] not in said  # but never the key itself

        assert main(["ensure-key", "--env-file", str(env_file)]) == 0  # second run: no-op
        assert env_file.read_text().count("DATA_KEY=") == 1
        assert "NOTHING can be read back" not in capsys.readouterr().out
    finally:
        get_settings.cache_clear()


def test_status_reports_without_secrets(env, capsys):
    target, _ = env
    _fill(target)
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "list_items" in out and "Schema version:  2" in out
    for secret in SECRETS:
        assert secret not in out


def test_startup_stops_with_one_sentence_when_the_key_is_wrong(env, capsys):
    target, keys = env
    keys(generate_key())
    _fill(target)
    keys(generate_key())
    with pytest.raises(SystemExit):
        prepare_storage()
    assert "doesn't match this database" in capsys.readouterr().err


def test_app_starts_and_logs_where_the_data_is(env, capsys):
    with TestClient(app):  # runs the startup checks
        pass
    assert "health data encrypted with key" in capsys.readouterr().err


# --- rotation ---------------------------------------------------------------------


def test_rotate_key_then_the_old_key_can_go(env):
    target, keys = env
    old, new = generate_key(), generate_key()
    keys(old)
    _fill(target)

    keys(new, previous=old)
    done = rotate_key()
    assert done["list_items"] == 1 and done["list_history"] >= 2

    keys(new)  # old key removed
    assert MedListStore(target).list_items()[0].notes == "keep this between us"
    assert RecordStore(target).list_labs()[0].name == "Hemoglobin A1c"

    keys(old)  # and the old key alone no longer opens it
    with pytest.raises(KeyProblem):
        MedListStore(target)


def test_rotate_without_the_old_key_changes_nothing(env):
    target, keys = env
    old = generate_key()
    keys(old)
    _fill(target)
    before = dump_text(target)

    keys(generate_key())
    with pytest.raises(KeyProblem):
        rotate_key()
    keys(old)
    assert dump_text(target) == before


# --- migration -----------------------------------------------------------------------


def test_migrate_a_plain_text_file_into_the_configured_database(tmp_path, env, capsys):
    target, _ = env
    old = tmp_path / "old.sqlite3"
    item = make_v1_file(old)
    before = old.read_bytes()

    assert main(["migrate", "--from", str(old)]) == 0
    assert "row counts match" in capsys.readouterr().out

    assert old.read_bytes() == before  # the source is only read
    assert MedListStore(target).get_item(item.id).notes == "keep this between us"
    assert RecordStore(target).list_all()[0].source_filename == "Mark_cardiology_2026.pdf"
    assert AuthStore(target).get_user()[0].username == "mark"
    dump = dump_text(target)
    for secret in SECRETS:
        assert secret not in dump, secret


def test_migrate_an_encrypted_file_and_sign_in_still_works(tmp_path, env, monkeypatch):
    target, keys = env
    keys(generate_key())
    source = str(tmp_path / "source.sqlite3")
    with monkeypatch.context() as m:  # the source is a real SQLite file in both runs
        m.setattr(db_module, "_test_route", None)
        _fill(source)
        AuthStore(source).create_user("mark", "a long household password")
        source_history = len(MedListStore(source).history())

    copied = migrate(source)

    assert copied["list_items"] == 1 and copied["auth_users"] == 1
    assert "auth_sessions" not in copied  # every browser signs in again
    assert AuthStore(target).check_credentials("mark", "a long household password")
    assert len(MedListStore(target).history()) == source_history


def test_migrate_refuses_a_database_that_already_has_data(tmp_path, env):
    target, _ = env
    _fill(target)
    old = tmp_path / "old.sqlite3"
    make_v1_file(old)
    before = dump_text(target)
    with pytest.raises(MigrationRefused, match="already has data"):
        migrate(str(old))
    assert dump_text(target) == before


def test_migrate_refuses_a_missing_source(tmp_path, env):
    with pytest.raises(MigrationRefused, match="no file"):
        migrate(str(tmp_path / "nope.sqlite3"))
