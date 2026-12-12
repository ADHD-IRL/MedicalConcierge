"""Opening the database at startup, and the jobs behind `python -m app.storage`:
status, copying an existing database into a new one, and key rotation."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

from app.storage.crypto import KeyProblem, Keyring, keyring_from_settings
from app.storage.db import Database, database_target, describe_target
from app.storage.schema import (
    DATA_TABLES,
    SCHEMA_VERSION,
    SEALED,
    TABLE_COLUMNS,
    ensure_schema,
    forget_ready,
    insert_rows,
    key_check_id,
    open_row,
    read_rows,
    seal_row,
    update_row,
    write_key_check,
)

_LINE = "=" * 66


# --- startup ----------------------------------------------------------------------


def prepare_storage() -> str:
    """Opens the database before the app takes requests, so a missing key or
    an unreachable database is one plain message at startup instead of an
    error on every page. Returns the line it logged."""
    target = database_target()
    try:
        keys = keyring_from_settings()
        db = Database(target)
        ensure_schema(db, keys)
        tls = db.connection_is_encrypted()
    except KeyProblem as exc:
        _stop(str(exc))
    except Exception as exc:  # noqa: BLE001 - say what failed, then stop
        _stop(f"Could not open {describe_target(target)}: {type(exc).__name__}: {exc}")

    line = f"Data: {describe_target(target)}, health data encrypted with key {keys.current_id}"
    if tls is True:
        line += ", connection encrypted (TLS)"
    elif tls is False:
        line += ". WARNING: the connection to the database is NOT encrypted; add sslmode=require to DATABASE_URL"
    print(line, file=sys.stderr, flush=True)
    return line


def _stop(message: str):
    print(f"\n{_LINE}\n  Medical Concierge can't start:\n  {message}\n{_LINE}\n",
          file=sys.stderr, flush=True)
    raise SystemExit(1)


# --- status -----------------------------------------------------------------------


@dataclass
class Status:
    where: str
    schema_version: str | None
    key_configured: str
    key_of_data: str | None
    tls: bool | None
    counts: dict[str, int] = field(default_factory=dict)


def status() -> Status:
    target = database_target()
    keys = keyring_from_settings()
    db = Database(target)
    ensure_schema(db, keys)
    with db.connect() as conn:
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE name = 'schema_version'").fetchone()
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLE_COLUMNS}
        data_key = key_check_id(conn)
    return Status(describe_target(target), version[0] if version else None, keys.current_id,
                  data_key, db.connection_is_encrypted(), counts)


# --- copying one database into another -------------------------------------------


class MigrationRefused(RuntimeError):
    pass


def _source_version(db: Database) -> int:
    tables = set(db.tables())
    if not tables & set(TABLE_COLUMNS):
        raise MigrationRefused(f"{describe_target(db.target)} has no Medical Concierge data.")
    if "schema_meta" not in tables:
        return 1
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM schema_meta WHERE name = 'schema_version'").fetchone()
    return int(row[0]) if row else 1


def _has_data(db: Database) -> bool:
    with db.connect() as conn:
        return any(
            conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() is not None
            for t in (*DATA_TABLES, "auth_users")
        )


def migrate(source: str, target: str | None = None, keys: Keyring | None = None) -> dict[str, int]:
    """Copies everything from `source` (a SQLite file or Postgres URL, plain
    text or already encrypted) into the configured database, sealing it with
    the current key. The source is only read. Sign-in sessions are not
    copied, so every browser signs in again. Returns rows copied per table.

    Refuses to copy into a database that already holds data, so running it
    twice can't duplicate or overwrite anything."""
    keys = keys or keyring_from_settings()
    target = target or database_target()
    src = Database(source, routed=False)
    dst = Database(target)
    if src.dialect == "sqlite":
        from pathlib import Path

        if not Path(source).is_file():
            raise MigrationRefused(f"There is no file at {source}.")
    if src.target == dst.target:
        raise MigrationRefused("The source and the destination are the same database.")

    version = _source_version(src)
    if version > SCHEMA_VERSION:
        raise MigrationRefused(f"{describe_target(source)} is from a newer version of the app.")
    plaintext_source = version < 2

    ensure_schema(dst, keys)
    if _has_data(dst):
        raise MigrationRefused(
            f"{describe_target(dst.target)} already has data, so nothing was copied. "
            "Migrate into an empty database."
        )

    present = set(src.tables())
    copied: dict[str, int] = {}
    with src.connect() as sconn:
        tables = {t: read_rows(sconn, t) for t in TABLE_COLUMNS
                  if t in present and t != "auth_sessions"}

    with dst.connect() as dconn:
        for table, rows in tables.items():
            if table in SEALED:
                rows = [seal_row(table, open_row(table, r, keys, allow_plaintext=plaintext_source), keys)
                        for r in rows]
            insert_rows(dconn, table, rows)
            copied[table] = len(rows)
        write_key_check(dconn, keys)
    forget_ready(dst.target)

    with dst.connect() as dconn:
        for table, expected in copied.items():
            found = dconn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if found != expected:
                raise RuntimeError(f"{table}: copied {expected} rows but found {found}.")
    return copied


# --- key rotation -------------------------------------------------------------------


def rotate_key(keys: Keyring | None = None) -> dict[str, int]:
    """Re-seals every value with the current key. Old values open with a key
    from DATA_KEY_PREVIOUS. Returns rows re-sealed per table."""
    keys = keys or keyring_from_settings()
    db = Database(database_target())
    ensure_schema(db, keys)
    done: dict[str, int] = {}
    with db.connect() as conn:
        if db.dialect == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(7268201)")
        for table in SEALED:
            rows = read_rows(conn, table)
            for row in rows:
                update_row(conn, table, seal_row(table, open_row(table, row, keys), keys))
            done[table] = len(rows)
        write_key_check(conn, keys)
    forget_ready(db.target)  # the next open re-checks against the new key
    return done
