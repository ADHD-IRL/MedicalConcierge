"""Encrypted, automatic backups of the whole database. SQLite only.

One file, one PC: losing the disk would lose the history. While the app runs
it takes a consistent snapshot (SQLite's online backup API, safe while in use)
once a day, compresses it, encrypts it with AES-256-GCM, and keeps the newest
`BACKUP_KEEP` files. The default folder is in OneDrive, so a copy leaves the
PC - which is why it is encrypted first.

With DATABASE_URL set the record is in Postgres and this does not apply: a
snapshot of DB_PATH would be of a file nothing writes any more. Postgres is
backed up with pg_dump, which deploy/README.md and docs/DATABASE.md cover.
Rather than take a backup that looks fine and holds nothing, every entry
point here refuses and says so.

The key lives in backend/.env as BACKUP_KEY. Without it the backups cannot be
read, so it must also be kept somewhere off this PC (a password manager).

    python -m app.backup init            create a key in backend/.env
    python -m app.backup now             take a backup immediately
    python -m app.backup status          where, how many, newest
    python -m app.backup restore FILE OUTDIR    decrypt a backup into a new folder
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import logging
import os
import secrets
import sqlite3
import sys
import tempfile
import zipfile
from io import BytesIO
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings

log = logging.getLogger("medconcierge.backup")

ON_POSTGRES = (
    "The record is in Postgres, and this backup copies the SQLite file. "
    "A snapshot of DB_PATH would hold whatever was there before the move, "
    "not the record in use. Back Postgres up with pg_dump instead - see "
    "Backups in deploy/README.md - and keep secrets/data_key somewhere "
    "else, because no dump can be read without it."
)

MAGIC = b"MCBAK1"   # one database, gzipped
MAGIC2 = b"MCBAK2"  # every person's database, as a zip (family profiles)
SUFFIX = ".mcbak"
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class BackupError(RuntimeError):
    pass


def unsupported_reason() -> str | None:
    """Why these backups do not apply, or None when they do. Checked by every
    entry point: the stale SQLite file that makes this dangerous is left in
    place by the documented move to Postgres, so it usually exists."""
    from app.storage.db import database_target, is_postgres

    return ON_POSTGRES if is_postgres(database_target()) else None


def default_dir() -> Path:
    onedrive = Path(os.environ.get("OneDrive") or Path.home() / "OneDrive")
    if onedrive.is_dir():
        return onedrive / "Medical Concierge backups"
    return Path(get_settings().db_path).resolve().parent / "backups"


def backup_dir() -> Path:
    configured = get_settings().backup_dir.strip()
    return Path(configured).expanduser() if configured else default_dir()


def key_set() -> bool:
    """A key is configured (BACKUP_KEY or BACKUP_KEY_FILE), valid or not."""
    s = get_settings()
    return bool(s.backup_key.strip() or s.backup_key_file.strip())


def _configured_key_text() -> str:
    s = get_settings()
    if s.backup_key.strip() and s.backup_key_file.strip():
        raise BackupError("Both BACKUP_KEY and BACKUP_KEY_FILE are set. Set one.")
    path = s.backup_key_file.strip()
    if path:
        try:
            return Path(path).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise BackupError(
                f"BACKUP_KEY_FILE points at {path}, which can't be read ({exc.strerror})."
            ) from None
    return s.backup_key


def _key(raw: str | None = None) -> bytes:
    raw = (raw if raw is not None else _configured_key_text()).strip()
    if not raw:
        raise BackupError("No BACKUP_KEY set. Run: python -m app.backup init")
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception as exc:  # noqa: BLE001
        raise BackupError("BACKUP_KEY is not valid base64.") from exc
    if len(key) != 32:
        raise BackupError("BACKUP_KEY must be 32 bytes (base64).")
    return key


def new_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def configured() -> bool:
    if unsupported_reason() is not None:
        return False
    try:
        _key()
        return True
    except BackupError:
        return False


def _snapshot(db_path: str) -> bytes:
    """Consistent copy of a live SQLite database."""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "snap.sqlite3"
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return target.read_bytes()


def encrypt(plain: bytes, key: bytes, magic: bytes = MAGIC) -> bytes:
    nonce = secrets.token_bytes(12)
    body = gzip.compress(plain) if magic == MAGIC else plain
    return magic + nonce + AESGCM(key).encrypt(nonce, body, magic)


def decrypt(blob: bytes, key: bytes) -> tuple[bytes, bytes]:
    """Returns (magic, plaintext)."""
    magic = blob[:len(MAGIC)]
    if magic not in (MAGIC, MAGIC2):
        raise BackupError("Not a Conductor backup file.")
    nonce, body = blob[len(magic):len(magic) + 12], blob[len(magic) + 12:]
    try:
        plain = AESGCM(key).decrypt(nonce, body, magic)
    except Exception as exc:  # noqa: BLE001
        raise BackupError("Could not decrypt - wrong BACKUP_KEY, or the file is damaged.") from exc
    return magic, (gzip.decompress(plain) if magic == MAGIC else plain)


def _bundle() -> bytes:
    from app.people import all_db_files

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, path in all_db_files().items():
            if path.exists():
                zf.writestr(arcname, _snapshot(str(path)))
    return buf.getvalue()


def list_backups(folder: Path | None = None) -> list[Path]:
    folder = folder or backup_dir()
    if not folder.is_dir():
        return []
    return sorted(folder.glob(f"medconcierge-*{SUFFIX}"), key=lambda p: p.name, reverse=True)


def run_backup(folder: Path | None = None) -> Path:
    settings = get_settings()
    reason = unsupported_reason()
    if reason is not None:
        raise BackupError(reason)
    key = _key()
    db = Path(settings.db_path)
    if not db.exists():
        raise BackupError(f"No database at {db}.")
    folder = folder or backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"medconcierge-{datetime.now():%Y%m%d-%H%M%S}{SUFFIX}"
    tmp = out.with_suffix(".partial")
    tmp.write_bytes(encrypt(_bundle(), key, MAGIC2))
    tmp.replace(out)  # never leave a half-written file that looks complete
    for old in list_backups(folder)[max(1, settings.backup_keep):]:
        try:
            old.unlink()
        except OSError:
            pass
    return out


def restore(src: Path, out: Path, key: str | None = None) -> list[Path]:
    """Decrypts a backup into `out`: a database file for an old single-file
    backup, or a folder (main.sqlite3 + people/) for a household backup."""
    if out.exists():
        raise BackupError(f"{out} already exists - restore to a new name.")
    magic, plain = decrypt(src.read_bytes(), _key(key))
    written: list[Path] = []
    if magic == MAGIC:
        out.write_bytes(plain)
        written.append(out)
    else:
        out.mkdir(parents=True)
        with zipfile.ZipFile(BytesIO(plain)) as zf:
            for name in zf.namelist():
                if name.startswith("/") or ".." in Path(name).parts:
                    raise BackupError(f"Unexpected path in backup: {name}")
                target = out / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(name))
                written.append(target)
    for path in written:
        with sqlite3.connect(path) as conn:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError(f"{path.name} failed its integrity check.")
    return written


@dataclass
class Status:
    configured: bool
    folder: str
    count: int
    last_at: datetime | None
    unsupported: str | None = None


def status() -> Status:
    reason = unsupported_reason()
    if reason is not None:
        # Any files in the folder predate the move to Postgres. Reporting
        # their count and date would read as "backups are current".
        return Status(False, str(backup_dir()), 0, None, reason)
    files = list_backups()
    last = datetime.fromtimestamp(files[0].stat().st_mtime) if files else None
    return Status(True if configured() else False, str(backup_dir()), len(files), last)


async def scheduler(stop: asyncio.Event) -> None:
    """Runs inside the app: back up when the newest backup is older than the
    interval, checking hourly. Quiet when no key is configured."""
    settings = get_settings()
    reason = unsupported_reason()
    if reason is not None:
        log.warning("Backups are OFF: %s", reason)
        return
    if not configured():
        log.warning("Backups are OFF: no BACKUP_KEY. Run: python -m app.backup init")
        return
    interval = timedelta(hours=max(1, settings.backup_interval_hours))
    while not stop.is_set():
        try:
            st = status()
            if st.last_at is None or datetime.now() - st.last_at >= interval:
                path = await asyncio.to_thread(run_backup)
                log.warning("Backup written: %s", path)
        except Exception as exc:  # noqa: BLE001 - a failed backup must not stop the app
            log.error("Backup failed: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=3600)
        except asyncio.TimeoutError:
            pass


# --- command line -------------------------------------------------------------


def _init() -> int:
    reason = unsupported_reason()
    if reason is not None:
        print(f"Error: {reason}")
        return 1
    if get_settings().backup_key_file.strip():
        print("BACKUP_KEY_FILE is set, so the key comes from that file. Nothing to create.")
        return 0
    text = _ENV_FILE.read_text(encoding="utf-8") if _ENV_FILE.exists() else ""
    for line in text.splitlines():
        if line.strip().startswith("BACKUP_KEY=") and line.split("=", 1)[1].strip():
            print(f"A BACKUP_KEY already exists in {_ENV_FILE}. Not replacing it.")
            return 0
    sep = "" if not text or text.endswith("\n") else "\n"
    with _ENV_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{sep}# Encrypts backups. Keep a copy OFF this PC (password manager) - "
                f"without it backups cannot be restored.\nBACKUP_KEY={new_key()}\n")
    print(f"Backup key created in {_ENV_FILE} (BACKUP_KEY).")
    print("Copy that value into your password manager now. Restart the app to start backups.")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    try:
        if cmd == "init":
            return _init()
        if cmd == "now":
            print(f"Backup written: {run_backup()}")
            return 0
        if cmd == "status":
            st = status()
            if st.unsupported:
                print(f"These backups are off: {st.unsupported}")
                return 0
            print(f"Key configured: {st.configured}\nFolder: {st.folder}\nBackups: {st.count}\n"
                  f"Newest: {st.last_at or 'none'}")
            return 0
        if cmd == "restore" and len(argv) == 4:
            for path in restore(Path(argv[2]), Path(argv[3])):
                print(f"Restored {path}")
            if unsupported_reason() is not None:
                print("The record is in Postgres, so do not copy these over DB_PATH. Bring the "
                      "restored file in with: python -m app.storage migrate --from "
                      "<main.sqlite3>")
            else:
                print("With the app stopped, copy main.sqlite3 over the database (DB_PATH) and "
                      "the people folder next to it.")
            return 0
    except BackupError as exc:
        print(f"Error: {exc}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
