"""Encryption of health data before it reaches the database.

Every medicine, lab result, document name, chat turn, panel review and
baseline is sealed with AES-256-GCM in the app, so the database (Postgres or
the SQLite file), its backups and anything that can read them hold only
ciphertext. The key comes from DATA_KEY or DATA_KEY_FILE and never touches the
database or the repository.

Sealed values look like `mc1.<key id>.<base64 nonce+ciphertext+tag>`. Each is
bound to where it lives (table, column and row id), so a sealed value copied
into another row or column fails to open instead of being shown as that row's
data.

Rotation: put the new key in DATA_KEY and the old one in DATA_KEY_PREVIOUS,
run `python -m app.storage rotate-key`, then remove the old key.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_BYTES = 32
NONCE_BYTES = 12
SEALED_PREFIX = "mc1."
BLIND_PREFIX = "bi1."

GENERATE_HINT = (
    "Make one with:  python -m app.storage generate-key  "
    "(Docker: python3 deploy/make-secrets.py). "
    "Keep a copy somewhere safe and separate from the data: without it the "
    "records cannot be read back."
)


class KeyProblem(RuntimeError):
    """The key is missing, malformed, or doesn't match the stored data. The
    message says which, in plain words."""


class SealedValueError(RuntimeError):
    """A stored value didn't decrypt: wrong key, or it was altered or moved."""


def generate_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(KEY_BYTES)).decode("ascii").rstrip("=")


def parse_key(text: str, setting: str = "DATA_KEY") -> bytes:
    cleaned = text.strip()
    if not cleaned:
        raise KeyProblem(f"{setting} is empty. {GENERATE_HINT}")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    for decode in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            raw = decode(padded)
        except (binascii.Error, ValueError):
            continue
        if len(raw) == KEY_BYTES:
            return raw
    raise KeyProblem(
        f"{setting} is not a valid key: it must be {KEY_BYTES} random bytes in "
        f"base64 (about 43 characters), not a password. {GENERATE_HINT}"
    )


def _derive(master: bytes, purpose: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=purpose).derive(master)


@dataclass(frozen=True)
class _Key:
    id: str
    aead: AESGCM
    index_key: bytes


def _make_key(master: bytes) -> _Key:
    key_id = hashlib.sha256(b"medconcierge key id\x00" + master).hexdigest()[:8]
    return _Key(
        id=key_id,
        aead=AESGCM(_derive(master, b"medconcierge data encryption v1")),
        index_key=_derive(master, b"medconcierge blind index v1"),
    )


class Keyring:
    """The current key, which seals everything new, plus any previous keys,
    which are only used to open values written before a rotation."""

    def __init__(self, current: bytes, previous: list[bytes] | tuple[bytes, ...] = ()) -> None:
        self.current = _make_key(current)
        self._by_id = {self.current.id: self.current}
        for raw in previous:
            key = _make_key(raw)
            self._by_id.setdefault(key.id, key)

    @property
    def current_id(self) -> str:
        return self.current.id

    @property
    def key_ids(self) -> list[str]:
        return list(self._by_id)

    def seal(self, plaintext: str, where: str) -> str:
        nonce = os.urandom(NONCE_BYTES)
        body = self.current.aead.encrypt(nonce, plaintext.encode("utf-8"), where.encode("utf-8"))
        encoded = base64.urlsafe_b64encode(nonce + body).decode("ascii").rstrip("=")
        return f"{SEALED_PREFIX}{self.current.id}.{encoded}"

    def open(self, sealed: str, where: str) -> str:
        if not is_sealed(sealed):
            raise SealedValueError(f"{where}: stored value is not encrypted")
        try:
            _, key_id, encoded = sealed.split(".", 2)
        except ValueError:
            raise SealedValueError(f"{where}: stored value is malformed") from None
        key = self._by_id.get(key_id)
        if key is None:
            raise SealedValueError(
                f"{where}: written with key {key_id}, which is not configured "
                f"(configured: {', '.join(self._by_id)}). If you rotated keys, "
                "put the old key in DATA_KEY_PREVIOUS."
            )
        try:
            blob = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            plain = key.aead.decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], where.encode("utf-8"))
        except (InvalidTag, binascii.Error, ValueError):
            raise SealedValueError(
                f"{where}: stored value failed its integrity check (altered, "
                "or copied from another row)"
            ) from None
        return plain.decode("utf-8")

    def blind_index(self, value: str) -> str:
        """A keyed fingerprint: equal inputs give equal outputs, so the
        database can still tell two entries are the same medicine, but the
        value reveals nothing without the key."""
        digest = hmac.new(self.current.index_key, value.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{BLIND_PREFIX}{digest}"


def is_sealed(value: object) -> bool:
    return isinstance(value, str) and value.startswith(SEALED_PREFIX)


def where(table: str, column: str, row_id: str) -> str:
    """The context a value is bound to."""
    return f"{table}.{column}:{row_id}"


# --- loading the key from settings ---------------------------------------------


def _read_file(path: str, setting: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise KeyProblem(f"{setting} points at {path}, which can't be read ({exc.strerror}).") from None


def _current_key_text(settings) -> tuple[str, str]:
    if settings.data_key.strip() and settings.data_key_file.strip():
        raise KeyProblem(
            "Both DATA_KEY and DATA_KEY_FILE are set. Set one: with Docker, "
            "remove DATA_KEY from backend/.env (the key comes from secrets/data_key)."
        )
    if settings.data_key.strip():
        return settings.data_key, "DATA_KEY"
    if settings.data_key_file.strip():
        return _read_file(settings.data_key_file.strip(), "DATA_KEY_FILE"), "DATA_KEY_FILE"
    raise KeyProblem(
        "No encryption key is configured, so health data can't be stored or read. "
        "Set DATA_KEY (or DATA_KEY_FILE). " + GENERATE_HINT
    )


def _previous_key_texts(settings) -> list[tuple[str, str]]:
    found = [(k, "DATA_KEY_PREVIOUS") for k in settings.data_key_previous.split(",") if k.strip()]
    if settings.data_key_previous_file.strip():
        text = _read_file(settings.data_key_previous_file.strip(), "DATA_KEY_PREVIOUS_FILE")
        found += [(line, "DATA_KEY_PREVIOUS_FILE") for line in text.splitlines() if line.strip()]
    return found


def keyring_from_settings(settings=None) -> Keyring:
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    current_text, current_setting = _current_key_text(settings)
    previous = tuple(_previous_key_texts(settings))
    return _cached_keyring(current_text.strip(), current_setting, previous)


@lru_cache(maxsize=8)
def _cached_keyring(current_text: str, setting: str, previous: tuple[tuple[str, str], ...]) -> Keyring:
    return Keyring(
        parse_key(current_text, setting),
        [parse_key(text, name) for text, name in previous],
    )
