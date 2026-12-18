"""The public beta setup (deploy/beta/) and the backup key read from a file.

The Caddy and Compose files are checked for real by the deploy-config CI
job; these tests catch the mistakes pytest can see: the pieces disagreeing
with each other, and add-tester.py writing the wrong thing.
"""

from __future__ import annotations

import base64
import importlib.util
import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from app import backup
from app.config import get_settings

REPO = Path(__file__).resolve().parents[2]
BETA = REPO / "deploy" / "beta"


def _load_add_tester():
    spec = importlib.util.spec_from_file_location("add_tester", BETA / "add-tester.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["add_tester"] = module
    spec.loader.exec_module(module)
    return module


add_tester = _load_add_tester()


def _yaml(path: Path):
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


# --- add-tester.py -----------------------------------------------------------


@pytest.fixture
def fake_repo(tmp_path):
    (tmp_path / "deploy" / "beta" / "sites").mkdir(parents=True)
    return tmp_path


def _decodes_to_32_bytes(text: str) -> bool:
    raw = text.strip()
    return len(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))) == 32


def test_add_tester_writes_keys_env_and_site(fake_repo):
    made = add_tester.add_tester(fake_repo, "Beta.Example.com")
    tid = made["id"]
    assert re.fullmatch(r"[a-z][a-z0-9]{7}", tid)
    assert made["address"] == f"https://{tid}.beta.example.com"

    folder = fake_repo / "testers" / tid
    env = add_tester.read_env(folder / "env")
    assert env == {"TESTER_ID": tid, "BETA_DOMAIN": "beta.example.com"}

    data_key = (folder / "data_key").read_text()
    backup_key = (folder / "backup_key").read_text()
    assert _decodes_to_32_bytes(data_key) and _decodes_to_32_bytes(backup_key)
    assert data_key != backup_key

    site = (fake_repo / "deploy" / "beta" / "sites" / f"{tid}.caddy").read_text()
    assert f"{tid}.beta.example.com {{" in site
    assert f"import /etc/caddy/conductor-site.caddy conductor-{tid}:8000" in site

    if os.name != "nt":  # Windows has no Unix permissions to check.
        assert (folder.stat().st_mode & 0o777) == 0o700


def test_add_tester_keys_are_new_every_time(fake_repo):
    a = add_tester.add_tester(fake_repo, "beta.example.com")
    b = add_tester.add_tester(fake_repo, "beta.example.com")
    assert a["id"] != b["id"]
    read = lambda m: (m["folder"] / "data_key").read_text()  # noqa: E731
    assert read(a) != read(b)


def test_add_tester_never_overwrites(fake_repo):
    add_tester.add_tester(fake_repo, "beta.example.com", tester_id="k7m2q8xa")
    before = (fake_repo / "testers" / "k7m2q8xa" / "data_key").read_text()
    with pytest.raises(add_tester.Problem, match="already exists"):
        add_tester.add_tester(fake_repo, "beta.example.com", tester_id="k7m2q8xa")
    assert (fake_repo / "testers" / "k7m2q8xa" / "data_key").read_text() == before


@pytest.mark.parametrize("domain", ["localhost", "beta example.com", "https://beta.example.com",
                                    "beta.example.com/x", "-bad.example.com", ""])
def test_add_tester_refuses_bad_domains(fake_repo, domain):
    with pytest.raises(add_tester.Problem):
        add_tester.add_tester(fake_repo, domain)
    assert not (fake_repo / "testers").exists()


def test_add_tester_refuses_bad_ids(fake_repo):
    for bad in ("../etc", "ABCDEFGH", "1abcdefg", "short"):
        with pytest.raises(add_tester.Problem):
            add_tester.add_tester(fake_repo, "beta.example.com", tester_id=bad)


def test_add_tester_without_domain_says_so(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(add_tester, "ROOT", tmp_path)
    assert add_tester.main([]) == 1
    assert "BETA_DOMAIN" in capsys.readouterr().out


# --- the beta files agree with each other --------------------------------------


def test_app_uses_sqlite_and_its_own_keys():
    app = _yaml(BETA / "app.yml")["services"]["app"]
    env = app["environment"]
    assert "DATABASE_URL" not in env  # family profiles and backups need SQLite
    assert env["DATA_KEY_FILE"] == "/run/secrets/data_key"
    assert env["BACKUP_KEY_FILE"] == "/run/secrets/backup_key"
    assert env["BACKUP_DIR"].startswith("/data/")  # inside the tester's volume
    assert "ports" not in app  # only the proxy is public


def test_app_trusts_forwarded_addresses_from_the_proxy_only():
    proxy = _yaml(BETA / "proxy.yml")["services"]["proxy"]
    app = _yaml(BETA / "app.yml")["services"]["app"]
    proxy_ip = proxy["networks"]["beta"]["ipv4_address"]
    assert app["environment"]["FORWARDED_ALLOW_IPS"] == proxy_ip


def test_proxy_and_apps_share_one_network():
    proxy = _yaml(BETA / "proxy.yml")
    app = _yaml(BETA / "app.yml")
    assert app["networks"]["beta"] == {"name": proxy["networks"]["beta"]["name"], "external": True}


def test_site_file_points_at_the_apps_network_alias(fake_repo):
    tid = add_tester.add_tester(fake_repo, "beta.example.com")["id"]
    site = (fake_repo / "deploy" / "beta" / "sites" / f"{tid}.caddy").read_text()
    alias = _yaml(BETA / "app.yml")["services"]["app"]["networks"]["beta"]["aliases"][0]
    assert alias.replace("${TESTER_ID}", tid) + ":8000" in site


def test_proxy_mounts_everything_the_caddyfiles_import():
    mounts = _yaml(BETA / "proxy.yml")["services"]["proxy"]["volumes"]
    targets = {m.split(":")[1] for m in mounts}
    assert {"/etc/caddy/Caddyfile", "/etc/caddy/conductor-site.caddy", "/etc/caddy/sites"} <= targets
    caddyfile = (BETA / "Caddyfile").read_text()
    assert "import /etc/caddy/sites/*.caddy" in caddyfile


def test_private_setup_mounts_the_shared_site_file():
    compose = _yaml(REPO / "docker-compose.yml")["services"]
    for name in ("proxy", "proxy-lan"):
        assert any(m.endswith(":/etc/caddy/conductor-site.caddy:ro") for m in compose[name]["volumes"]), name
    assert "import /etc/caddy/conductor-site.caddy app:8000" in (REPO / "deploy" / "Caddyfile").read_text()


def test_shared_site_file_keeps_the_security_headers():
    shared = (REPO / "deploy" / "caddy" / "conductor-site.caddy").read_text()
    for needle in ("Strict-Transport-Security", "Content-Security-Policy", 'Cache-Control "no-store"',
                   "X-Frame-Options", "max_size 32MB", "reverse_proxy {args[0]}"):
        assert needle in shared


def test_tester_keys_and_shared_settings_are_ignored_by_git():
    ignored = (REPO / ".gitignore").read_text().splitlines()
    for entry in ("testers/", "deploy/beta/sites/*.caddy", "deploy/beta/app-shared.env", ".env"):
        assert entry in ignored


# --- BACKUP_KEY_FILE -----------------------------------------------------------


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    db = tmp_path / "live.sqlite3"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE t (v TEXT)")
        c.execute("INSERT INTO t VALUES ('hello')")
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.delenv("BACKUP_KEY", raising=False)
    monkeypatch.delenv("BACKUP_KEY_FILE", raising=False)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_backup_key_from_a_file(db_env, monkeypatch):
    key = backup.new_key()
    (db_env / "backup_key").write_text(key + "\n")  # trailing newline, as add-tester writes
    monkeypatch.setenv("BACKUP_KEY_FILE", str(db_env / "backup_key"))
    get_settings.cache_clear()

    assert backup.key_set() and backup.configured()
    path = backup.run_backup()
    out = db_env / "restored"
    backup.restore(path, out, key=key)  # the same key, given directly, opens it
    assert out.exists()


def test_backup_key_file_and_value_both_set_is_refused(db_env, monkeypatch):
    (db_env / "backup_key").write_text(backup.new_key())
    monkeypatch.setenv("BACKUP_KEY_FILE", str(db_env / "backup_key"))
    monkeypatch.setenv("BACKUP_KEY", backup.new_key())
    get_settings.cache_clear()
    with pytest.raises(backup.BackupError, match="Set one"):
        backup.run_backup()


def test_unreadable_backup_key_file_says_which_setting(db_env, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY_FILE", str(db_env / "missing"))
    get_settings.cache_clear()
    assert backup.key_set()  # so the scheduler starts and logs the problem
    assert not backup.configured()
    with pytest.raises(backup.BackupError, match="BACKUP_KEY_FILE"):
        backup.run_backup()


def test_no_backup_key_at_all(db_env):
    assert not backup.key_set()
    with pytest.raises(backup.BackupError, match="No BACKUP_KEY"):
        backup.run_backup()
