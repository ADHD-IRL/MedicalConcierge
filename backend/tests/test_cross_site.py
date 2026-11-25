"""A link or form on another website must not be able to change or erase
the record.

The review that prompted this showed that a plain HTML form on any site,
posting to /api/reset, erased everything: no sign-in, no token, and the
browser happily sent it. These tests replay that attack and its variants and
check each one is now refused with the record left intact - and that every
route that changes data, at both /api and /api/v1, is covered.
"""

import re

import pytest
from fastapi.testclient import TestClient

from app.auth import guard
from app.config import get_settings
from app.main import app
from app.normalization.rxnorm_client import RxNormClient
from app.schemas import RxNormMatch
from tests.conftest import sign_in

EVIL = "https://evil.example"
# What a hidden form on another site produces: a form-encoded POST, no
# custom headers possible.
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "xs.sqlite3"))
    get_settings.cache_clear()

    async def fake_match(self, name, context=None):
        return RxNormMatch(rxcui="6809", canonical_name=name.lower(),
                           match_score=100.0, normalization_confidence=1.0)

    monkeypatch.setattr(RxNormClient, "find_best_match", fake_match)
    yield sign_in(TestClient(app))
    get_settings.cache_clear()


def _victims_browser(client):
    """The victim's own browser, visiting a hostile page: it holds the
    signed-in cookies but - like any HTML form - cannot add the X-CSRF-Token
    header. Sharing the cookies models the worst case, a browser that sends
    them cross-site despite SameSite=Strict."""
    return TestClient(app, cookies=client.cookies)


def _items(client):
    return client.get("/api/list").json()["items"]


# --- the original attack, now refused -----------------------------------------


def test_link_on_another_site_can_no_longer_wipe_the_record(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin", "dosage": "5 mg"})
    assert len(_items(client)) == 1

    browser = _victims_browser(client)
    attack = browser.post("/api/reset", data={"x": "1"},
                          headers={**FORM, "Origin": EVIL, "Sec-Fetch-Site": "cross-site"})

    assert attack.status_code == 403
    assert "another site" in attack.json()["detail"]
    assert attack.headers["content-type"].startswith("application/json")  # no archive PDF
    assert len(_items(client)) == 1, "the record must be untouched"


@pytest.mark.parametrize("headers", [
    {"Origin": EVIL},                                  # older browser, no Sec-Fetch-Site
    {"Sec-Fetch-Site": "cross-site"},                  # Origin stripped
    {"Sec-Fetch-Site": "same-site"},                   # a sibling subdomain
    {"Origin": "null", "Sec-Fetch-Site": "cross-site"},  # page that hides its referrer
    {"Origin": "null"},
    {"Origin": "http://testserver.evil.example"},      # look-alike host
    {"Origin": "http://testserver:9999"},              # same host, other port
    {"Origin": EVIL, "X-CSRF-Token": "guess"},
])
def test_every_variant_of_the_cross_site_wipe_is_refused(client, headers):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})

    res = _victims_browser(client).post("/api/reset", data={"x": "1"}, headers={**FORM, **headers})

    assert res.status_code == 403
    assert len(_items(client)) == 1


def test_same_origin_but_no_token_is_refused(client):
    """Even if a request looks same-origin (say, from a page served on the
    same host by something else), it still needs the session's token."""
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    browser = _victims_browser(client)

    no_token = browser.post("/api/reset", headers={"Origin": "http://testserver"})
    wrong_token = browser.post("/api/reset", headers={"X-CSRF-Token": "not-the-token"})

    assert no_token.status_code == 403 and "security token" in no_token.json()["detail"]
    assert wrong_token.status_code == 403
    assert len(_items(client)) == 1


def test_without_a_sign_in_nothing_can_be_read_or_wiped(client):
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    stranger = TestClient(app)  # no cookies: the default for a cross-site form

    assert stranger.post("/api/reset").status_code == 401
    assert stranger.get("/api/export?format=json").status_code == 401
    assert stranger.get("/api/list").status_code == 401
    assert len(_items(client)) == 1


def test_dns_rebinding_page_cannot_read_the_record(client):
    """The review's second finding: a request with a foreign Host header got
    the full export. A page that re-points its own domain at this machine has
    none of the app's cookies, so it now gets nothing."""
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    rebinder = TestClient(app, base_url="http://evil.example:8000")

    res = rebinder.get("/api/export?format=json", headers={"Host": "evil.example:8000"})

    assert res.status_code == 401


def test_the_real_page_can_still_start_over(client):
    """The protection must not break the feature: from the app's own page,
    with its token, Start over still archives and erases."""
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})

    res = client.post("/api/reset", headers={"Origin": "http://testserver",
                                             "Sec-Fetch-Site": "same-origin"})

    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert _items(client) == []


def test_behind_a_proxy_that_rewrites_host(client, monkeypatch):
    """Caddy keeps the Host header; a proxy that doesn't can either send
    X-Forwarded-Host or have its address listed in TRUSTED_ORIGINS."""
    client.post("/api/list/items", json={"kind": "medicine", "name": "Warfarin"})
    origin = {"Origin": "https://concierge.example.ts.net", "Sec-Fetch-Site": "same-origin"}

    assert client.post("/api/baselines", json={"name": "a"}, headers=origin).status_code == 403
    assert client.post("/api/baselines", json={"name": "b"}, headers={
        **origin, "X-Forwarded-Host": "concierge.example.ts.net"}).status_code == 200

    monkeypatch.setenv("TRUSTED_ORIGINS", "https://concierge.example.ts.net")
    get_settings.cache_clear()
    assert client.post("/api/baselines", json={"name": "c"}, headers=origin).status_code == 200


def test_sign_in_cookies_are_locked_down(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "c.sqlite3"))
    get_settings.cache_clear()
    res = TestClient(app).post("/api/auth/setup", json={
        "username": "a", "password": "long enough password", "setup_code": guard.current_setup_code()})
    cookies = {c.split("=", 1)[0]: c.lower() for c in res.headers.get_list("set-cookie")}

    assert "httponly" in cookies["mc_session"]
    assert "samesite=strict" in cookies["mc_session"]
    assert "samesite=strict" in cookies["mc_csrf"]
    assert "httponly" not in cookies["mc_csrf"]  # the page's own script reads it
    get_settings.cache_clear()


def test_secure_flag_set_when_served_over_https(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "s.sqlite3"))
    get_settings.cache_clear()
    res = TestClient(app).post("/api/auth/setup", headers={"X-Forwarded-Proto": "https"}, json={
        "username": "a", "password": "long enough password", "setup_code": guard.current_setup_code()})

    assert all("secure" in c.lower() for c in res.headers.get_list("set-cookie"))
    get_settings.cache_clear()


def test_the_app_refuses_to_be_framed_by_another_site(client):
    res = client.get("/api/list")
    assert res.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in res.headers["content-security-policy"]


# --- coverage: every route is behind the gate ----------------------------------

ALWAYS_OPEN = {"/health", "/auth/status", "/auth/setup", "/auth/login"}


def _api_routes():
    # Read from the OpenAPI schema rather than app.routes: it lists every
    # route with its full prefix, however FastAPI nests included routers.
    for path, operations in sorted(app.openapi()["paths"].items()):
        if path.startswith("/api"):
            for method in sorted(operations):
                yield method.upper(), path


def _concrete(path):
    return re.sub(r"\{[^}]+\}", "x", path)


def _subpath(path):
    return path.removeprefix("/api/v1").removeprefix("/api")


def test_route_list_covers_both_prefixes():
    paths = {p for _, p in _api_routes()}
    assert "/api/reset" in paths and "/api/v1/reset" in paths
    assert len(paths) > 30


@pytest.mark.parametrize("method,path", list(_api_routes()))
def test_every_route_needs_a_sign_in(tmp_path, monkeypatch, method, path):
    if _subpath(path) in ALWAYS_OPEN:
        pytest.skip("reachable before signing in by design")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.sqlite3"))
    get_settings.cache_clear()

    res = TestClient(app).request(method, _concrete(path))

    assert res.status_code == 401, f"{method} {path} answered without a sign-in"
    get_settings.cache_clear()


@pytest.mark.parametrize("method,path", [(m, p) for m, p in _api_routes() if m != "GET"])
def test_every_change_refuses_other_sites_and_missing_tokens(client, method, path):
    browser = _victims_browser(client)
    url = _concrete(path)

    cross_site = browser.request(method, url, headers={"Origin": EVIL, "X-CSRF-Token":
                                                       client.headers["X-CSRF-Token"]})
    assert cross_site.status_code == 403, f"{method} {path} accepted a request from another site"

    if _subpath(path) not in ALWAYS_OPEN:
        no_token = browser.request(method, url)
        assert no_token.status_code == 403, f"{method} {path} accepted a change without the token"
