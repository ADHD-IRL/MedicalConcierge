import hashlib
import os

import httpx
import pytest

# Every test runs with encryption on, as the app does. A fixed test key;
# never use it for real data.
TEST_DATA_KEY = "dGVzdC1rZXktbm90LWZvci1yZWFsLWRhdGEtMDAwMDA"
os.environ.setdefault("DATA_KEY", TEST_DATA_KEY)

# Never read backend/.env during tests: it holds the real DATA_KEY and
# BACKUP_KEY on a machine where the app runs, and tests that clear a setting
# from the environment would silently pick the real value up from it.
from app.config import Settings  # noqa: E402

Settings.model_config["env_file"] = None

from app.auth import guard  # noqa: E402
from app.storage import db as db_module  # noqa: E402
from app.storage import schema as schema_module  # noqa: E402

# Set TEST_DATABASE_URL to run the whole suite against Postgres: each test's
# SQLite path is mapped to its own schema in that database, dropped after.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()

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


def _schema_for(path: str) -> str:
    return "t_" + hashlib.sha1(path.encode()).hexdigest()[:16]


@pytest.fixture(autouse=True)
def _database_backend(request):
    if request.node.get_closest_marker("postgres_only") and not TEST_DATABASE_URL:
        pytest.skip("needs TEST_DATABASE_URL")
    if not TEST_DATABASE_URL or request.node.get_closest_marker("sqlite_only"):
        yield
        return

    import psycopg

    created: list[str] = []

    def route(target: str) -> str:
        if db_module.is_postgres(target):
            return target
        schema = _schema_for(target)
        if schema not in created:
            with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
                conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            created.append(schema)
        return f"{TEST_DATABASE_URL}#schema={schema}"

    db_module._test_route = route
    try:
        yield
    finally:
        db_module._test_route = None
        db_module.close_pools()
        schema_module.forget_ready()
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            for schema in created:
                conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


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
