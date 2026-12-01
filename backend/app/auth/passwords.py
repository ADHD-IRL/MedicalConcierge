"""Password hashing with scrypt from the standard library.

scrypt is deliberately slow and memory-hard, so a stolen database file does
not hand over the password: each guess costs real time and memory. No extra
dependency is needed - `hashlib.scrypt` ships with every Python this app
supports.

Stored format: ``scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>``. The parameters
travel with the hash, so they can be raised later without breaking existing
sign-ins.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

_N, _R, _P = 2**14, 8, 1  # ~16 MB and a few tens of ms per check
_DKLEN = 32
_MAXMEM = 64 * 1024 * 1024

MIN_LENGTH = 10
MAX_LENGTH = 1024


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=_DKLEN
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt, _N, _R, _P)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = _derive(password, salt, int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# Checked against when the username is wrong, so a wrong username takes as
# long as a wrong password and the response time gives nothing away.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def burn_time(password: str) -> None:
    verify_password(password, _DUMMY_HASH)


def problem_with(password: str) -> str | None:
    """A plain-language reason the password can't be used, or None."""
    if len(password) < MIN_LENGTH:
        return (
            f"Use at least {MIN_LENGTH} characters. A short phrase is easiest to "
            "remember, like three or four words."
        )
    if len(password) > MAX_LENGTH:
        return f"That password is too long (the limit is {MAX_LENGTH} characters)."
    if password.strip() == "":
        return "The password can't be only spaces."
    return None
