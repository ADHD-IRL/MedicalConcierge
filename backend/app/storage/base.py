"""What every store shares: the database, the key, and sealing helpers."""

from __future__ import annotations

from app.storage.crypto import keyring_from_settings, where
from app.storage.db import Database
from app.storage.schema import ensure_schema


class SealedStore:
    def __init__(self, target: str) -> None:
        self._db = Database(target)
        self._keys = keyring_from_settings()
        ensure_schema(self._db, self._keys)

    def _connect(self):
        return self._db.connect()

    def _seal(self, table: str, column: str, row_id: str, value: str | None) -> str | None:
        if value is None:
            return None
        return self._keys.seal(value, where(table, column, row_id))

    def _open(self, table: str, column: str, row_id: str, value: str | None) -> str | None:
        if value is None:
            return None
        return self._keys.open(value, where(table, column, row_id))

    def _payloads(self, table: str, rows) -> list[str]:
        """Opens (id, payload) rows from a SELECT."""
        return [self._open(table, "payload", r[0], r[1]) for r in rows]
