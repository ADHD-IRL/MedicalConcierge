import httpx
import pytest

from app.auth import guard

TEST_USERNAME = "household"
TEST_PASSWORD = "correct horse battery staple"


def sign_in(client):
    """Creates the household sign-in through the real first-run flow and
    leaves `client` signed in, sending the CSRF token the way the web page
    does. API tests go through the same gate a browser does."""
    res = client.post("/api/auth/setup", json={
        "username": TEST_USERNAME,
        "password": TEST_PASSWORD,
        "setup_code": guard.current_setup_code(),
    })
    assert res.status_code == 200, res.text
    client.headers["X-CSRF-Token"] = client.cookies.get(guard.CSRF_COOKIE)
    return client


@pytest.fixture(autouse=True)
def _fresh_login_throttle():
    guard.throttle.reset()
    yield
    guard.throttle.reset()


@pytest.fixture(autouse=True)
def _no_live_network(request, monkeypatch):
    """Keeps the suite off the real internet.

    Twelve tests across test_assistant, test_labs_and_loop and test_panel stub
    the Anthropic client but not the RxNorm one, so ingesting a document in
    those tests made a live call to rxnav.nlm.nih.gov: 15 per run. They passed
    either way, because RxNormClient catches httpx.HTTPError and degrades to an
    unnormalized record, which is why nobody noticed. But it made the suite
    depend on an NLM service being up and quick, which is not something CI
    should rest on.

    Raising ConnectError here is the same thing the client already sees when
    the network is unavailable, so those tests take the path they were already
    taking whenever rxnav was unreachable. Anything that genuinely needs the
    network can ask for it with @pytest.mark.live_network, and tests that stub
    httpx themselves still override this, since they do it in the test body.
    """

    if "live_network" in request.keywords:
        yield
        return

    def _blocked(*args, **kwargs):
        raise httpx.ConnectError("live network is blocked in tests; stub this call")

    async def _blocked_async(*args, **kwargs):
        raise httpx.ConnectError("live network is blocked in tests; stub this call")

    monkeypatch.setattr(httpx, "get", _blocked)
    monkeypatch.setattr(httpx.AsyncClient, "get", _blocked_async)
    yield
