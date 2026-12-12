#!/usr/bin/env python3
"""Creates the two secrets the Docker setup needs, in ./secrets/:

    db_password   the Postgres password (the app and the database share it)
    data_key      the key that encrypts health data before it is stored

Run once, from the folder with docker-compose.yml:

    python3 deploy/make-secrets.py

It never overwrites an existing secret. BACK UP secrets/data_key somewhere
separate from the server (a password manager, a USB stick): without it the
records cannot be read, and a backup of the database is useless.

No Python on the host? The same with openssl:
    mkdir -p secrets
    openssl rand -base64 32 > secrets/data_key
    openssl rand -hex 24 > secrets/db_password
"""

import base64
import os
import secrets
import sys
from pathlib import Path

SECRETS = {
    "data_key": lambda: base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
    "db_password": lambda: secrets.token_urlsafe(24),
}


def main() -> int:
    folder = Path(__file__).resolve().parent.parent / "secrets"
    folder.mkdir(exist_ok=True)
    try:
        folder.chmod(0o700)  # only you can list or open the folder
    except OSError:
        pass
    for name, make in SECRETS.items():
        path = folder / name
        if path.exists():
            print(f"kept     {path} (already exists)")
            continue
        path.write_text(make() + "\n", encoding="utf-8")
        # Readable by the containers' own users; the folder keeps others out.
        path.chmod(0o644)
        print(f"created  {path}")
    print("\nBack up secrets/data_key somewhere separate from this machine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
