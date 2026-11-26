"""Storage for normalized records and lab results.

Postgres or SQLite (see app/storage/db.py); the document name, lab names and
dates, and every payload are sealed with the app's key before they're written
(see app/storage/crypto.py). Tables are defined in app/storage/schema.py.
"""

from __future__ import annotations

import json

from app.schemas import LabResult, NormalizedRecord
from app.storage.base import SealedStore


class RecordStore(SealedStore):
    """`target` is a Postgres URL or a SQLite file path."""

    def save_all(self, records: list[NormalizedRecord]) -> None:
        with self._connect() as conn:
            for record in records:
                conn.execute(
                    "INSERT INTO records "
                    "(id, kind, source_filename, overall_confidence, needs_review, created_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, "
                    "source_filename = excluded.source_filename, "
                    "overall_confidence = excluded.overall_confidence, "
                    "needs_review = excluded.needs_review, created_at = excluded.created_at, "
                    "payload = excluded.payload",
                    (
                        record.id,
                        record.kind.value,
                        self._seal("records", "source_filename", record.id, record.source_filename),
                        record.overall_confidence,
                        int(record.needs_review),
                        record.created_at.isoformat(),
                        self._seal("records", "payload", record.id, record.model_dump_json()),
                    ),
                )

    def clear_all(self) -> None:
        """Deletes every stored record and lab result. Only called by the
        reset flow, after the archive PDF has been generated."""
        with self._connect() as conn:
            conn.execute("DELETE FROM records")
            conn.execute("DELETE FROM labs")

    # --- lab results ---------------------------------------------------------

    def save_labs(self, labs: list[LabResult]) -> None:
        if not labs:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO labs (id, name, collected_date, created_at, payload) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET name = excluded.name, "
                "collected_date = excluded.collected_date, created_at = excluded.created_at, "
                "payload = excluded.payload",
                [
                    (lab.id,
                     self._seal("labs", "name", lab.id, lab.name),
                     self._seal("labs", "collected_date", lab.id, lab.collected_date),
                     lab.created_at.isoformat(),
                     self._seal("labs", "payload", lab.id, lab.model_dump_json()))
                    for lab in labs
                ],
            )

    def list_labs(self) -> list[LabResult]:
        """Newest collection date first, so the panel sees current values at
        the top and can tell when a result is too old to rely on."""
        with self._connect() as conn:
            rows = conn.execute("SELECT id, payload FROM labs").fetchall()
        labs = [LabResult.model_validate(json.loads(p)) for p in self._payloads("labs", rows)]
        labs.sort(key=lambda l: (l.collected_date or "", l.created_at.isoformat()), reverse=True)
        return labs

    def list_all(self, kind: str | None = None) -> list[NormalizedRecord]:
        query = "SELECT id, payload FROM records"
        params: tuple = ()
        if kind is not None:
            query += " WHERE kind = ?"
            params = (kind,)
        query += " ORDER BY created_at DESC"

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()

        return [NormalizedRecord.model_validate(json.loads(p)) for p in self._payloads("records", rows)]
