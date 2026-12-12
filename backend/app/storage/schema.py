"""The database schema, in one place, and the steps that bring an existing
database up to date.

Versions:

- **1**: the original plain-text SQLite layout (no `schema_meta` table).
- **2**: health data sealed with the app's key (see app/storage/crypto.py);
  `list_items.match_key` becomes a keyed fingerprint. A version-1 file is
  upgraded in place the first time the app opens it, then compacted so the
  old plain text doesn't linger in free pages.

Which columns are sealed is decided here (SEALED) and nowhere else. Columns
left readable are ids, timestamps, kinds and statuses, the numbers the app
sorts by, and the sign-in tables (which hold only a username, a scrypt
password hash and SHA-256 session hashes).
"""

from __future__ import annotations

import json
import threading

from app.storage.crypto import (
    BLIND_PREFIX,
    KeyProblem,
    Keyring,
    SealedValueError,
    is_sealed,
    where,
)
from app.storage.db import Connection, Database

SCHEMA_VERSION = 2
KEY_CHECK_PLAINTEXT = "medconcierge key check"

# {TS} is a timestamp kept as ISO-8601 text. Postgres compares text by
# collation, which can ignore punctuation; "C" compares bytes, exactly as
# SQLite does, so ORDER BY and expiry checks behave identically.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_filename TEXT,
    overall_confidence {REAL} NOT NULL,
    needs_review INTEGER NOT NULL,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS labs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    collected_date TEXT,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS list_items (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    match_key TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS list_history (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    timestamp {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_item ON list_history (item_id, timestamp);
CREATE TABLE IF NOT EXISTS baselines (
    id TEXT PRIMARY KEY,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    role TEXT NOT NULL,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_owner_created
    ON chat_messages (owner_id, created_at);
CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS panel_reviews (
    id TEXT PRIMARY KEY,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS symptoms (
    id TEXT PRIMARY KEY,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS visits (
    id TEXT PRIMARY KEY,
    date {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS care_checkins (
    id TEXT PRIMARY KEY,
    created_at {TS} NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at {TS} NOT NULL,
    sort INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS auth_users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at {TS} NOT NULL,
    updated_at {TS} NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_household_account ON auth_users ({ONE});
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    csrf_token TEXT NOT NULL,
    created_at {TS} NOT NULL,
    expires_at {TS} NOT NULL
)
"""

_DIALECT = {
    "sqlite": {"TS": "TEXT", "REAL": "REAL", "ONE": "(1)"},
    "postgres": {"TS": 'TEXT COLLATE "C"', "REAL": "DOUBLE PRECISION", "ONE": "(true)"},
}

# Every table and its columns, in a fixed order, for copying and rotation.
# The first column is the row id the sealed values are bound to.
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "records": ("id", "kind", "source_filename", "overall_confidence", "needs_review",
                "created_at", "payload"),
    "labs": ("id", "name", "collected_date", "created_at", "payload"),
    "list_items": ("id", "status", "match_key", "payload"),
    "list_history": ("id", "item_id", "timestamp", "payload"),
    "baselines": ("id", "created_at", "payload"),
    "chat_messages": ("id", "owner_id", "role", "created_at", "payload"),
    "observations": ("id", "status", "created_at", "payload"),
    "panel_reviews": ("id", "created_at", "payload"),
    "profile": ("id", "payload"),
    "symptoms": ("id", "created_at", "payload"),
    "visits": ("id", "date", "payload"),
    "care_checkins": ("id", "created_at", "payload"),
    "people": ("id", "name", "created_at", "sort"),
    "auth_users": ("id", "username", "password_hash", "created_at", "updated_at"),
    "auth_sessions": ("token_hash", "user_id", "csrf_token", "created_at", "expires_at"),
}

SEALED: dict[str, tuple[str, ...]] = {
    "records": ("source_filename", "payload"),
    "labs": ("name", "collected_date", "payload"),
    "list_items": ("payload",),
    "list_history": ("payload",),
    "baselines": ("payload",),
    "chat_messages": ("payload",),
    "observations": ("payload",),
    "panel_reviews": ("payload",),
    "profile": ("payload",),
    "symptoms": ("payload",),
    "visits": ("payload",),
    "care_checkins": ("payload",),
    "people": ("name",),
}

# Health data for the "does this database already hold something" check that
# guards a migration (not the sign-in). `people` is sealed like the rest but
# deliberately left out here: the registry writes a "Me" row the first time it
# is opened, so counting it would make a database that has only ever been
# started look occupied and refuse a migration into it.
DATA_TABLES = tuple(t for t in SEALED if t != "people")


def schema_sql(dialect: str) -> str:
    return _SCHEMA.format(**_DIALECT[dialect])


# --- sealing whole rows ---------------------------------------------------------


def _match_key_for(payload_json: str) -> str:
    from app.schemas import MedListItem
    from app.storage.med_list import _match_key

    item = MedListItem.model_validate(json.loads(payload_json))
    return _match_key(item.kind.value, item.ingredient_rxcui, item.rxcui,
                      item.canonical_name or item.name)


def open_row(table: str, row: dict, keys: Keyring, allow_plaintext: bool = False) -> dict:
    """Returns the row with every sealed column opened. `allow_plaintext` is
    only for reading a version-1 database during an upgrade."""
    out = dict(row)
    row_id = row[TABLE_COLUMNS[table][0]]
    for column in SEALED.get(table, ()):
        value = row.get(column)
        if value is None:
            continue
        if is_sealed(value):
            out[column] = keys.open(value, where(table, column, row_id))
        elif not allow_plaintext:
            raise SealedValueError(f"{where(table, column, row_id)}: stored value is not encrypted")
    return out


def seal_row(table: str, row: dict, keys: Keyring) -> dict:
    """The inverse of open_row, with the current key. Also refreshes the
    medicine fingerprint, which changes whenever the key does."""
    out = dict(row)
    row_id = row[TABLE_COLUMNS[table][0]]
    if table == "list_items":
        out["match_key"] = keys.blind_index(_match_key_for(row["payload"]))
    for column in SEALED.get(table, ()):
        value = row.get(column)
        if value is not None:
            out[column] = keys.seal(value, where(table, column, row_id))
    return out


def read_rows(conn: Connection, table: str) -> list[dict]:
    columns = TABLE_COLUMNS[table]
    rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
    return [dict(zip(columns, r)) for r in rows]


def update_row(conn: Connection, table: str, row: dict) -> None:
    columns = TABLE_COLUMNS[table]
    key, rest = columns[0], columns[1:]
    conn.execute(
        f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in rest)} WHERE {key} = ?",
        [row[c] for c in rest] + [row[key]],
    )


def insert_rows(conn: Connection, table: str, rows: list[dict]) -> None:
    columns = TABLE_COLUMNS[table]
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [[r[c] for c in columns] for r in rows],
    )


# --- schema_meta ----------------------------------------------------------------


def _meta(conn: Connection, name: str) -> str | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


def _set_meta(conn: Connection, name: str, value: str) -> None:
    conn.execute(
        "INSERT INTO schema_meta (name, value) VALUES (?, ?) "
        "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
        (name, value),
    )


def _key_check_where() -> str:
    return where("schema_meta", "value", "key_check")


def write_key_check(conn: Connection, keys: Keyring) -> None:
    _set_meta(conn, "key_check", keys.seal(KEY_CHECK_PLAINTEXT, _key_check_where()))


def key_check_id(conn: Connection) -> str | None:
    """Which key the stored data was last sealed with."""
    sealed = _meta(conn, "key_check")
    return sealed.split(".", 2)[1] if sealed and is_sealed(sealed) else None


def _verify_key(conn: Connection, keys: Keyring) -> None:
    sealed = _meta(conn, "key_check")
    if sealed is None:
        write_key_check(conn, keys)
        return
    try:
        ok = keys.open(sealed, _key_check_where()) == KEY_CHECK_PLAINTEXT
    except SealedValueError:
        ok = False
    if not ok:
        raise KeyProblem(
            f"The encryption key doesn't match this database: its data was sealed "
            f"with key {key_check_id(conn) or '(unknown)'}, but the configured key "
            f"is {keys.current_id}. Restore the original DATA_KEY. If you are "
            "rotating keys, put the old key in DATA_KEY_PREVIOUS."
        )


# --- bringing a database up to date ---------------------------------------------

_ready: set[tuple[str, tuple[str, ...]]] = set()
_ready_lock = threading.Lock()


def ensure_schema(db: Database, keys: Keyring) -> None:
    """Creates any missing tables, upgrades an older database, and confirms
    the key opens the stored data. Postgres checks once per process; SQLite
    checks on every open, as it always has (a deleted file is recreated)."""
    ready_key = (db.target, tuple(keys.key_ids))
    if db.dialect == "postgres":
        with _ready_lock:
            if ready_key in _ready:
                return
    upgraded = False
    with db.connect() as conn:
        if db.dialect == "postgres":
            # Two app processes starting together must not both upgrade.
            conn.execute("SELECT pg_advisory_xact_lock(7268201)")
        conn.executescript(schema_sql(db.dialect))
        version = _meta(conn, "schema_version")
        if version is None:
            upgraded = _upgrade_from_v1(conn, keys)
            _set_meta(conn, "schema_version", str(SCHEMA_VERSION))
            write_key_check(conn, keys)
        elif int(version) > SCHEMA_VERSION:
            raise KeyProblem(
                f"This database was written by a newer version of the app "
                f"(schema {version}; this app knows {SCHEMA_VERSION}). Update the app."
            )
        else:
            _verify_key(conn, keys)
    if upgraded and db.dialect == "sqlite":
        _compact(db)
    if db.dialect == "postgres":
        with _ready_lock:
            _ready.add(ready_key)


def _upgrade_from_v1(conn: Connection, keys: Keyring) -> bool:
    """Seals every plain-text value in place. Returns True if anything was
    sealed. Values already sealed are left as they are."""
    changed = False
    for table in SEALED:
        for row in read_rows(conn, table):
            needs = any(row[c] is not None and not is_sealed(row[c]) for c in SEALED[table])
            needs = needs or (table == "list_items" and not str(row["match_key"]).startswith(BLIND_PREFIX))
            if not needs:
                continue
            update_row(conn, table, seal_row(table, open_row(table, row, keys, allow_plaintext=True), keys))
            changed = True
    return changed


def _compact(db: Database) -> None:
    """Rewrites the SQLite file so pages that held plain text are gone."""
    import sqlite3

    raw = sqlite3.connect(db.target, isolation_level=None)
    try:
        raw.execute("VACUUM")
    finally:
        raw.close()


def forget_ready(target: str | None = None) -> None:
    """Tests drop schemas between runs; this makes the next open check again."""
    with _ready_lock:
        if target is None:
            _ready.clear()
        else:
            _ready.difference_update({k for k in _ready if k[0] == target})
