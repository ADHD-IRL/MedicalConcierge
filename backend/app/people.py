"""Family profiles: several people in one household, each with their own record.

Each person's record is its own SQLite file, so nothing can leak between
people through a missed WHERE clause, and a person's record can later be
shared (or handed to a clinician) as a unit. The household's main database
keeps the sign-in and the list of people; the first person's record is the
main database itself, which is where everything lived before profiles.

The list of people lives in the configured database like everything else,
and each name is sealed with the data key: a household's names are the one
thing here that identifies it.

Which person a request is about comes from the `mc_person` cookie, so each
device remembers whose record it was looking at.
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.storage.base import SealedStore
from app.storage.db import database_target

COOKIE = "mc_person"
MAIN_ID = "main"
_ID_RE = re.compile(r"^[a-f0-9]{12}$")

current_person: ContextVar[str | None] = ContextVar("current_person", default=None)


@dataclass
class Person:
    id: str
    name: str
    created_at: str

    def as_dict(self, active: str | None = None) -> dict:
        return {"id": self.id, "name": self.name, "created_at": self.created_at,
                "active": self.id == active}


class PeopleStore(SealedStore):
    """The household's list of people. Always the main database: the registry
    says who exists, so it cannot itself live in a per-person record."""

    def __init__(self, main_db: str | None = None) -> None:
        super().__init__(main_db or database_target())
        with self._connect() as conn:
            # The first person is the main record, which already holds
            # whatever was there before profiles existed. This store is built
            # on every request that needs to know who it is about, so the
            # usual path has to stay a read; DO NOTHING covers the one moment
            # it is not, when two workers open a new database together.
            if conn.execute("SELECT 1 FROM people WHERE id = ?", (MAIN_ID,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO people (id, name, created_at, sort) VALUES (?, ?, ?, 0) "
                    "ON CONFLICT (id) DO NOTHING",
                    (MAIN_ID, self._seal("people", "name", MAIN_ID, "Me"),
                     datetime.utcnow().isoformat()),
                )

    def _rows(self, where: str = "", args: tuple = ()) -> list[Person]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, name, created_at FROM people {where} ORDER BY sort, created_at", args
            ).fetchall()
        return [Person(r[0], self._open("people", "name", r[0], r[1]), r[2]) for r in rows]

    def list(self) -> list[Person]:
        return self._rows()

    def get(self, person_id: str | None) -> Person | None:
        if not person_id or not (person_id == MAIN_ID or _ID_RE.match(person_id)):
            return None
        found = self._rows("WHERE id = ?", (person_id,))
        return found[0] if found else None

    def create(self, name: str) -> Person:
        pid = uuid.uuid4().hex[:12]
        with self._connect() as conn:
            sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM people").fetchone()[0]
            conn.execute("INSERT INTO people (id, name, created_at, sort) VALUES (?, ?, ?, ?)",
                         (pid, self._seal("people", "name", pid, name),
                          datetime.utcnow().isoformat(), sort))
        return self.get(pid)  # type: ignore[return-value]

    def rename(self, person_id: str, name: str) -> Person | None:
        with self._connect() as conn:
            conn.execute("UPDATE people SET name = ? WHERE id = ?",
                         (self._seal("people", "name", person_id, name), person_id))
        return self.get(person_id)


def people_dir() -> Path:
    return Path(get_settings().db_path).resolve().parent / "people"


def db_path_for(person_id: str) -> str:
    if person_id == MAIN_ID:
        return get_settings().db_path
    return str(people_dir() / f"{person_id}.sqlite3")


def active_id() -> str:
    """The person this request is about; the main record if none is chosen
    or the chosen one no longer exists."""
    pid = current_person.get()
    if pid and pid != MAIN_ID and PeopleStore().get(pid) is not None:
        return pid
    return MAIN_ID


def current_db_path() -> str:
    return db_path_for(active_id())


def all_db_files() -> dict[str, Path]:
    """Every person's database, keyed by the path it is stored under in a backup."""
    files = {"main.sqlite3": Path(get_settings().db_path)}
    for p in PeopleStore().list():
        if p.id != MAIN_ID:
            path = Path(db_path_for(p.id))
            if path.exists():
                files[f"people/{p.id}.sqlite3"] = path
    return files


class PersonContext:
    """ASGI middleware: reads the person cookie into `current_person`."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        pid = None
        for key, value in scope.get("headers", []):
            if key == b"cookie":
                for part in value.decode("latin-1").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == COOKIE:
                        pid = v.strip()
        token = current_person.set(pid)
        try:
            await self.app(scope, receive, send)
        finally:
            current_person.reset(token)
