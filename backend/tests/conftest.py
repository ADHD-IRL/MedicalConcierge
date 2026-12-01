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
