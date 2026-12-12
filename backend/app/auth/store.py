"""The household sign-in and its sessions, in the same database as the
records (tables in app/storage/schema.py).

One account, created on first visit. Sessions live server-side so signing
out (or changing the password) really ends them, and only a SHA-256 of each
session token is stored, so a copy of the database file does not contain a
working sign-in.

The reset flow ("Start over") never touches these tables: erasing the record
must not lock the owner out of their own app.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.auth.passwords import hash_password, verify_password
from app.storage.base import SealedStore

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class User:
    id: str
    username: str


@dataclass(frozen=True)
class Session:
    user: User
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class NewSession:
    """What the browser is given. `token` exists only here and in the cookie."""

    token: str
    session: Session


class AuthStore(SealedStore):
    """Nothing here is sealed (it holds no health data, and its secrets are
    already hashes), but it opens the database through the same door, so a
    missing or wrong key is reported before anyone can sign in."""

    # --- the account -----------------------------------------------------------

    def has_user(self) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM auth_users LIMIT 1").fetchone() is not None

    def get_user(self) -> tuple[User, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, username, password_hash FROM auth_users LIMIT 1"
            ).fetchone()
        return (User(row[0], row[1]), row[2]) if row else None

    def create_user(self, username: str, password: str) -> User | None:
        """Creates the one household account. Returns None if one already
        exists. The table allows only one row (a unique index on a constant),
        so two browsers racing through first-run setup can't both win, on
        either database."""
        user = User(str(uuid.uuid4()), username.strip())
        stamp = _now().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO auth_users (id, username, password_hash, created_at, updated_at) "
                "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM auth_users) "
                "ON CONFLICT DO NOTHING",
                (user.id, user.username, hash_password(password), stamp, stamp),
            )
        return user if cur.rowcount == 1 else None

    def check_credentials(self, username: str, password: str) -> User | None:
        found = self.get_user()
        if found is None:
            return None
        user, stored = found
        password_ok = verify_password(password, stored)
        name_ok = secrets.compare_digest(
            user.username.casefold().encode(), username.strip().casefold().encode()
        )
        return user if (password_ok and name_ok) else None

    def set_password(self, user_id: str, password: str) -> None:
        """Changes the password and ends every existing session, so a sign-in
        someone else may have is gone too."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE auth_users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(password), _now().isoformat(), user_id),
            )
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))

    # --- sessions --------------------------------------------------------------

    def create_session(self, user: User, days: int) -> NewSession:
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = _now()
        expires = now + timedelta(days=days)
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now.isoformat(),))
            conn.execute(
                "INSERT INTO auth_sessions (token_hash, user_id, csrf_token, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (_token_hash(token), user.id, csrf, now.isoformat(), expires.isoformat()),
            )
        return NewSession(token=token, session=Session(user, csrf, expires))

    def get_session(self, token: str | None) -> Session | None:
        if not token:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT s.csrf_token, s.expires_at, u.id, u.username "
                "FROM auth_sessions s JOIN auth_users u ON u.id = s.user_id "
                "WHERE s.token_hash = ?",
                (_token_hash(token),),
            ).fetchone()
        if row is None:
            return None
        expires = datetime.fromisoformat(row[1])
        if expires <= _now():
            self.delete_session(token)
            return None
        return Session(User(row[2], row[3]), row[0], expires)

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_token_hash(token),))
