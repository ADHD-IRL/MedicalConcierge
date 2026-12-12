"""One way to talk to the database, whichever database it is.

Two backends:

- **Postgres** when `DATABASE_URL` is set (the Docker setup). Connections come
  from a small pool and, in the shipped compose file, are TLS-only.
- **SQLite** at `DB_PATH` otherwise (the one-computer Windows setup, and the
  tests). Nothing to install or run.

Stores write their SQL once, with `?` placeholders and the upsert syntax both
databases share (`INSERT ... ON CONFLICT (id) DO UPDATE`); this module turns
`?` into Postgres's `%s` and hides the rest. Each `connect()` is one
transaction: committed when the block ends, rolled back if it raises.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

POSTGRES_SCHEMES = ("postgresql://", "postgres://")

# Set only by tests/conftest.py, to run the suite against Postgres: it maps
# each test's SQLite path to a schema of its own in the test database.
_test_route = None


def is_postgres(target: str) -> bool:
    return target.startswith(POSTGRES_SCHEMES)


def database_target(settings=None) -> str:
    """Where the app's data lives: the Postgres URL if one is configured,
    otherwise the SQLite file."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    return settings.database_url.strip() or settings.db_path


def describe_target(target: str) -> str:
    """For logs and status output: never includes a password."""
    if not is_postgres(target):
        return f"SQLite file {target}"
    from urllib.parse import urlsplit

    parts = urlsplit(target)
    host = parts.hostname or "localhost"
    port = f":{parts.port}" if parts.port else ""
    return f"Postgres {host}{port}{parts.path}"


class Connection:
    """The small surface the stores use: execute, executemany, executescript."""

    def __init__(self, raw: Any, dialect: str) -> None:
        self.raw = raw
        self.dialect = dialect

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.dialect == "postgres" else sql

    def execute(self, sql: str, params: Sequence[Any] = ()):
        if self.dialect == "postgres":
            cur = self.raw.cursor()
            cur.execute(self._sql(sql), tuple(params))
            return cur
        return self.raw.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: list[Sequence[Any]]):
        if not rows:
            return None
        if self.dialect == "postgres":
            cur = self.raw.cursor()
            cur.executemany(self._sql(sql), [tuple(r) for r in rows])
            return cur
        return self.raw.executemany(sql, [tuple(r) for r in rows])

    def executescript(self, script: str) -> None:
        if self.dialect == "postgres":
            with self.raw.cursor() as cur:
                for statement in _split_statements(script):
                    cur.execute(statement)
        else:
            # executescript commits on its own; fine for schema setup.
            self.raw.executescript(script)


def _split_statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]


class Database:
    """A handle on one database. Cheap to create: pools are shared per URL."""

    def __init__(self, target: str, routed: bool = True) -> None:
        # `routed=False` is for reading a source file during a migration,
        # which must stay the file it names even under the Postgres tests.
        if routed and _test_route is not None:
            target = _test_route(target)
        self.target = target
        self.dialect = "postgres" if is_postgres(target) else "sqlite"
        if self.dialect == "sqlite":
            Path(target).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        if self.dialect == "postgres":
            with _pool_for(self.target).connection() as raw:
                # The pool commits on a clean exit and rolls back on an error.
                yield Connection(raw, "postgres")
            return

        raw = sqlite3.connect(self.target)
        # Deleted rows are overwritten on disk, not just unlinked, so health
        # data removed by "Start over" doesn't linger in free pages.
        raw.execute("PRAGMA secure_delete = ON")
        try:
            yield Connection(raw, "sqlite")
            raw.commit()
        except BaseException:
            raw.rollback()
            raise
        finally:
            raw.close()

    def tables(self) -> list[str]:
        with self.connect() as conn:
            if self.dialect == "postgres":
                rows = conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
        return sorted(r[0] for r in rows)

    def connection_is_encrypted(self) -> bool | None:
        """True when this connection to Postgres uses TLS. None for SQLite,
        where there is no connection to encrypt."""
        if self.dialect != "postgres":
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
            ).fetchone()
        return bool(row and row[0])


# --- Postgres pools -------------------------------------------------------------

_pools: dict[str, Any] = {}
_pools_lock = threading.Lock()


def _pool_for(target: str):
    with _pools_lock:
        pool = _pools.get(target)
        if pool is None:
            pool = _pools[target] = _open_pool(target)
        return pool


def _open_pool(target: str):
    from psycopg_pool import ConnectionPool

    kwargs: dict[str, Any] = {}
    password = _password_from_file()
    if password:
        kwargs["password"] = password
    # `options` is how the tests give each test its own schema; the app
    # itself never sets it.
    pool = ConnectionPool(
        conninfo=_strip_test_schema(target),
        kwargs={**kwargs, **_schema_option(target)},
        min_size=1,
        max_size=10,
        open=True,
        name="medconcierge",
    )
    return pool


def _password_from_file() -> str:
    """The Postgres password, read from DATABASE_PASSWORD_FILE (a Docker
    secret) so it never sits in an environment variable or the URL."""
    from app.config import get_settings

    path = get_settings().database_password_file.strip()
    if not path:
        return ""
    return Path(path).read_text(encoding="utf-8").strip()


# Test support: "postgresql://...#schema=name" points a Database at its own
# schema. The fragment is never sent to the server.
def _strip_test_schema(target: str) -> str:
    return target.split("#", 1)[0]


def _schema_option(target: str) -> dict[str, str]:
    if "#schema=" not in target:
        return {}
    schema = target.split("#schema=", 1)[1]
    if not schema.replace("_", "").isalnum():
        raise ValueError(f"Bad schema name {schema!r}")
    return {"options": f"-c search_path={schema}"}


def close_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()
