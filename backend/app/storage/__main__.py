"""Database and key commands.

    python -m app.storage generate-key           print a new encryption key
    python -m app.storage ensure-key [--env-file .env]
                                                 add a key to .env if none is set
                                                 (exit 10 = a key was created)
    python -m app.storage status                 where the data is, which key, TLS
    python -m app.storage migrate --from PATH_OR_URL
                                                 copy an existing database in
    python -m app.storage rotate-key             re-encrypt with the current key

Docker:  docker compose exec app python -m app.storage status
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.config import get_settings
from app.storage.crypto import KeyProblem, SealedValueError, generate_key
from app.storage.db import describe_target


# ensure-key's exit code when it created a key, so a launcher can stop and
# make the warning be read. Not 1: nothing went wrong.
KEY_CREATED = 10


def _ensure_key(env_file: str) -> int:
    settings = get_settings()
    if settings.data_key.strip() or settings.data_key_file.strip():
        print("An encryption key is already configured. Nothing changed.")
        return 0
    path = Path(env_file)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if any(line.strip().startswith("DATA_KEY=") for line in existing.splitlines()):
        print(f"{path} already sets DATA_KEY. Nothing changed.")
        return 0
    with path.open("a", encoding="utf-8") as handle:
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write(f"DATA_KEY={generate_key()}\n")
    line = "!" * 70
    print(
        f"\n{line}\n"
        f"  A NEW ENCRYPTION KEY WAS JUST CREATED, in {path}\n"
        "\n"
        "  Everything you put in this app is encrypted with that key. It is\n"
        "  the only copy. If this computer is lost, stolen or wiped, the key\n"
        "  goes with it and NOTHING can be read back - not the records, and\n"
        "  not any backup of them either.\n"
        "\n"
        "  Copy it somewhere else now: a password manager, or a USB stick\n"
        "  you keep separately. It is the line beginning DATA_KEY=\n"
        f"{line}\n"
    )
    return KEY_CREATED


def _status() -> int:
    from app.storage.maintenance import status

    st = status()
    tls = {True: "encrypted (TLS)", False: "NOT encrypted", None: "local file, no network"}[st.tls]
    print(f"Database:        {st.where}")
    print(f"Schema version:  {st.schema_version}")
    print(f"Encryption key:  {st.key_configured} (data last sealed with {st.key_of_data})")
    print(f"Connection:      {tls}")
    for table, count in st.counts.items():
        print(f"  {table:<15} {count}")
    return 0


def _migrate(source: str) -> int:
    from app.storage.maintenance import MigrationRefused, migrate

    print(f"Copying {describe_target(source)} into the configured database...")
    try:
        copied = migrate(source)
    except MigrationRefused as exc:
        print(str(exc))
        return 1
    for table, count in copied.items():
        print(f"  {table:<15} {count}")
    print("Done, and the row counts match. Sign in again in each browser.")
    print("Check the app looks right, then delete the old file: it is not encrypted")
    print("if it came from an older version, and it is no longer used.")
    return 0


def _rotate() -> int:
    from app.storage.maintenance import rotate_key

    done = rotate_key()
    print(f"Re-encrypted {sum(done.values())} rows with the current key.")
    print("Now remove DATA_KEY_PREVIOUS (and the old key file) and restart the app.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.storage")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("generate-key", help="print a new random encryption key")
    ensure = sub.add_parser("ensure-key", help="add DATA_KEY to an env file if no key is set")
    ensure.add_argument("--env-file", default=".env")
    sub.add_parser("status", help="show the database, key and connection")
    mig = sub.add_parser("migrate", help="copy an existing database into the configured one")
    mig.add_argument("--from", dest="source", required=True,
                     help="a SQLite file path or a postgresql:// URL")
    sub.add_parser("rotate-key", help="re-encrypt everything with the current DATA_KEY")
    args = parser.parse_args(argv)

    if args.command == "generate-key":
        print(generate_key())
        return 0
    if args.command == "ensure-key":
        return _ensure_key(args.env_file)
    try:
        if args.command == "status":
            return _status()
        if args.command == "migrate":
            return _migrate(args.source)
        if args.command == "rotate-key":
            return _rotate()
    except (KeyProblem, SealedValueError) as exc:
        print(str(exc))
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
