"""Sign-in: first-run setup, signing in and out, password changes, the
guessing throttle, and the page redirect."""

import pytest
from fastapi.testclient import TestClient

from app.auth import guard
from app.auth.__main__ import reset_password
from app.auth.passwords import hash_password, verify_password
from app.config import get_settings
from app.main import app
from tests.conftest import TEST_PASSWORD, TEST_USERNAME, sign_in
from tests.dbtools import dump_text, execute


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "auth.sqlite3")
    monkeypatch.setenv("DB_PATH", path)
    get_settings.cache_clear()
    yield path
    get_settings.cache_clear()


def _setup(client, **overrides):
    body = {"username": "mark", "password": "a long household password",
            "setup_code": guard.current_setup_code(), **overrides}
    return client.post("/api/auth/setup", json=body)


def _login(client, username=TEST_USERNAME, password=TEST_PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


# --- passwords ---------------------------------------------------------------


def test_password_hash_is_salted_scrypt_and_verifies():
    a, b = hash_password("same password here"), hash_password("same password here")
    assert a.startswith("scrypt$") and a != b  # salted
    assert verify_password("same password here", a)
    assert not verify_password("Same password here", a)
    assert not verify_password("anything", "not-a-hash")


def test_no_plaintext_password_or_session_token_in_the_database(db):
    client = sign_in(TestClient(app))
    token = client.cookies.get(guard.SESSION_COOKIE)

    dump = dump_text(db)
    assert TEST_PASSWORD not in dump
    assert token not in dump


# --- first run ------------------------------------------------------------------


def test_first_visit_asks_to_create_a_sign_in(db):
    status = TestClient(app).get("/api/auth/status").json()
    assert status == {"setup_required": True, "setup_code_required": True,
                      "signed_in": False, "username": None, "csrf_token": None}


def test_setup_from_another_device_needs_the_code_from_the_log(db):
    client = TestClient(app)

    assert _setup(client, setup_code=None).status_code == 403
    assert _setup(client, setup_code="WRONG-CODE").status_code == 403
    assert client.get("/api/auth/status").json()["setup_required"] is True

    # case and dashes don't matter when typing it in
    code = guard.current_setup_code().lower().replace("-", " ")
    res = _setup(client, setup_code=code)
    assert res.status_code == 200
    assert res.json()["signed_in"] is True and res.json()["username"] == "mark"
    assert client.get("/api/list").status_code == 200  # signed straight in


def test_setup_on_the_same_computer_needs_no_code(db):
    """The Windows launcher case: browser and app on one machine."""
    local = TestClient(app, base_url="http://localhost:8000", client=("127.0.0.1", 51000))

    assert local.get("/api/auth/status").json()["setup_code_required"] is False
    assert _setup(local, setup_code=None).status_code == 200


def test_rebinding_page_on_this_computer_still_needs_the_code(db):
    """A hostile page that points its own domain at 127.0.0.1 arrives from
    loopback but with its own name in the Host header."""
    rebound = TestClient(app, base_url="http://evil.example:8000", client=("127.0.0.1", 51000))

    assert _setup(rebound, setup_code=None).status_code == 403
    assert TestClient(app).get("/api/auth/status").json()["setup_required"] is True


def test_setup_happens_once(db):
    assert _setup(TestClient(app)).status_code == 200
    second = _setup(TestClient(app), username="someone-else")
    assert second.status_code == 409
    assert _login(TestClient(app), "someone-else", "a long household password").status_code == 401


def test_setup_rejects_a_short_password(db):
    res = _setup(TestClient(app), password="short")
    assert res.status_code == 400 and "at least 10" in res.json()["detail"]
    assert TestClient(app).get("/api/auth/status").json()["setup_required"] is True


def test_setup_code_is_announced_in_the_log_until_the_account_exists(db, capsys):
    guard.announce_setup_if_needed()
    assert guard.current_setup_code() in capsys.readouterr().err

    sign_in(TestClient(app))
    guard.announce_setup_if_needed()
    assert capsys.readouterr().err == ""


# --- signing in and out ----------------------------------------------------------


def test_sign_in_and_out(db):
    sign_in(TestClient(app))
    client = TestClient(app)

    assert client.get("/api/list").status_code == 401
    assert _login(client, password="wrong password!").status_code == 401
    assert _login(client, username="nobody").status_code == 401

    res = _login(client, username=TEST_USERNAME.upper())  # username isn't case-sensitive
    assert res.status_code == 200
    client.headers["X-CSRF-Token"] = res.json()["csrf_token"]
    assert client.get("/api/list").status_code == 200

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/list").status_code == 401
    assert client.get("/api/auth/status").json()["signed_in"] is False


def test_sign_out_needs_the_token_so_other_sites_cant_sign_you_out(db):
    client = sign_in(TestClient(app))
    browser = TestClient(app, cookies=client.cookies)

    assert browser.post("/api/auth/logout").status_code == 403
    assert client.get("/api/list").status_code == 200


def test_signing_out_ends_the_session_on_the_server(db):
    """A copied cookie stops working once you sign out."""
    client = sign_in(TestClient(app))
    stolen = TestClient(app, cookies=client.cookies)
    client.post("/api/auth/logout")
    assert stolen.get("/api/list").status_code == 401


def test_expired_session_is_refused(db, monkeypatch):
    client = sign_in(TestClient(app))
    execute(db, "UPDATE auth_sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert client.get("/api/list").status_code == 401


def test_repeated_wrong_passwords_pause_sign_in(db):
    sign_in(TestClient(app))
    client = TestClient(app)

    for _ in range(guard.LoginThrottle.FREE_TRIES):
        assert _login(client, password="wrong password!").status_code == 401
    paused = _login(client)  # even the right password waits now
    assert paused.status_code == 429
    assert int(paused.headers["retry-after"]) > 0

    guard.throttle.reset()
    assert _login(client).status_code == 200


def test_behind_the_proxy_wrong_passwords_pause_only_that_device(db):
    """Behind Caddy every request comes from the proxy's address. The app
    trusts the proxy's forwarded address (FORWARDED_ALLOW_IPS in
    docker-compose.yml), so one device's wrong guesses don't lock out the
    others."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    proxied = ProxyHeadersMiddleware(app, trusted_hosts="*")
    sign_in(TestClient(app))
    guesser = TestClient(proxied, headers={"X-Forwarded-For": "100.64.0.9"})
    phone = TestClient(proxied, headers={"X-Forwarded-For": "100.64.0.2"})

    for _ in range(guard.LoginThrottle.FREE_TRIES):
        assert _login(guesser, password="wrong password!").status_code == 401
    assert _login(guesser).status_code == 429  # that device waits
    assert _login(phone).status_code == 200    # the others don't


def test_wrong_setup_codes_are_throttled_too(db):
    client = TestClient(app)
    for _ in range(guard.LoginThrottle.FREE_TRIES):
        _setup(client, setup_code="AAAA-AAAA")
    assert _setup(client).status_code == 429


# --- passwords: change and reset ---------------------------------------------


def test_change_password_signs_out_other_browsers(db):
    laptop = sign_in(TestClient(app))
    phone = TestClient(app)
    phone.headers["X-CSRF-Token"] = _login(phone).json()["csrf_token"]

    wrong = laptop.post("/api/auth/password", json={
        "current_password": "not it at all", "new_password": "a brand new passphrase"})
    assert wrong.status_code == 401

    res = laptop.post("/api/auth/password", json={
        "current_password": TEST_PASSWORD, "new_password": "a brand new passphrase"})
    assert res.status_code == 200
    laptop.headers["X-CSRF-Token"] = res.json()["csrf_token"]

    assert laptop.get("/api/list").status_code == 200  # this browser stays in
    assert phone.get("/api/list").status_code == 401   # every other one is out
    assert _login(TestClient(app)).status_code == 401
    assert _login(TestClient(app), password="a brand new passphrase").status_code == 200


def test_reset_password_from_the_command_line(db):
    client = sign_in(TestClient(app))
    store = guard.get_auth_store()

    assert reset_password(store, "short") is not None  # refused, nothing changed
    assert reset_password(store, "the recovered passphrase") is None

    assert client.get("/api/list").status_code == 401
    assert _login(TestClient(app), password="the recovered passphrase").status_code == 200


def test_start_over_keeps_the_sign_in(db):
    client = sign_in(TestClient(app))
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/list").status_code == 200
    assert _login(TestClient(app)).status_code == 200


# --- pages --------------------------------------------------------------------


def test_main_page_sends_you_to_sign_in_first(db):
    client = TestClient(app, follow_redirects=False)

    res = client.get("/")
    assert res.status_code == 303 and res.headers["location"] == "/signin.html"
    assert client.get("/index.html").status_code == 303
    assert client.get("/signin.html").status_code == 200
    assert client.get("/docs").status_code == 401

    sign_in(client)
    page = client.get("/")
    assert page.status_code == 200 and "Medical Concierge" in page.text


def test_health_stays_open_for_the_container_healthcheck(db):
    assert TestClient(app).get("/api/health").status_code == 200
    assert TestClient(app).get("/api/v1/health").status_code == 200
