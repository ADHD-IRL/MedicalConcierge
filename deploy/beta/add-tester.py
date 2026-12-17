#!/usr/bin/env python3
"""Adds a beta tester: their own address, keys and proxy site, in one step.

Run on the server, from the repository folder:

    python3 deploy/beta/add-tester.py

It makes:

    testers/<id>/env          the tester's id and domain (no secrets)
    testers/<id>/data_key     the key that encrypts their health data
    testers/<id>/backup_key   the key that encrypts their backups
    deploy/beta/sites/<id>.caddy   the proxy's site for their address

and prints the commands that start their copy. It never overwrites anything.

COPY BOTH KEYS INTO YOUR PASSWORD MANAGER straight away, one entry per
tester. Without data_key their record cannot be read, backups included.

The id is random (8 letters and digits) rather than the tester's name:
certificate names are published in public logs, so a name there would tell
the world who is testing a health app.

Needs only Python 3.8+ (no packages), so it runs on a fresh server.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import string
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
ID_RE = re.compile(r"^[a-z][a-z0-9]{7}$")
# Lowercase host name with at least one dot, e.g. beta.example.com.
DOMAIN_RE = re.compile(r"^(?=.{4,200}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class Problem(Exception):
    pass


def new_key() -> str:
    """32 random bytes, URL-safe base64 without padding: the format both
    DATA_KEY and BACKUP_KEY take."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")


def new_id() -> str:
    first = secrets.choice(string.ascii_lowercase)
    return first + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(7))


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    return values


def check_domain(domain: str) -> str:
    domain = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.match(domain):
        raise Problem(f"'{domain}' isn't a domain name like beta.example.com.")
    return domain


def _write(path: Path, text: str, mode: int) -> None:
    # "x": fail rather than overwrite, even if two runs race.
    with path.open("x", encoding="utf-8", newline="\n") as f:
        f.write(text)
    try:
        path.chmod(mode)
    except OSError:
        pass


def add_tester(root: Path, domain: str, tester_id: str | None = None) -> dict[str, Path | str]:
    domain = check_domain(domain)
    tester_id = tester_id or new_id()
    if not ID_RE.match(tester_id):
        raise Problem(f"'{tester_id}' isn't a valid tester id (8 lowercase letters and digits).")

    testers = root / "testers"
    folder = testers / tester_id
    site = root / "deploy" / "beta" / "sites" / f"{tester_id}.caddy"
    if folder.exists() or site.exists():
        raise Problem(f"Tester {tester_id} already exists. Nothing was changed.")

    testers.mkdir(exist_ok=True)
    folder.mkdir()
    try:
        # Only you can list or open the folder. The key files themselves are
        # readable (0644) because Docker hands them to the app's own user.
        folder.chmod(0o700)
    except OSError:
        pass

    _write(folder / "env",
           f"# Tester {tester_id}, added {date.today().isoformat()} by add-tester.py.\n"
           f"TESTER_ID={tester_id}\nBETA_DOMAIN={domain}\n", 0o644)
    _write(folder / "data_key", new_key() + "\n", 0o644)
    _write(folder / "backup_key", new_key() + "\n", 0o644)
    site.parent.mkdir(parents=True, exist_ok=True)
    _write(site,
           f"# Tester {tester_id}, added {date.today().isoformat()} by add-tester.py.\n"
           f"{tester_id}.{domain} {{\n"
           f"\timport /etc/caddy/conductor-site.caddy conductor-{tester_id}:8000\n"
           f"}}\n", 0o644)
    return {"id": tester_id, "address": f"https://{tester_id}.{domain}",
            "folder": folder, "site": site}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Add a Conductor beta tester.")
    parser.add_argument("--domain", help="The beta domain. Default: BETA_DOMAIN in deploy/beta/.env")
    args = parser.parse_args(argv)

    domain = args.domain or read_env(ROOT / "deploy" / "beta" / ".env").get("BETA_DOMAIN", "")
    if not domain:
        print("Error: no domain. Set BETA_DOMAIN in deploy/beta/.env, or pass --domain.")
        return 1
    try:
        made = add_tester(ROOT, domain)
    except Problem as exc:
        print(f"Error: {exc}")
        return 1

    tid = made["id"]
    print(f"Tester id: {tid}")
    print(f"Address:   {made['address']}")
    print(f"Keys:      {made['folder']}/data_key and backup_key")
    print()
    print("1. Copy both keys into your password manager now, labelled with the tester id.")
    print("2. Start their copy:")
    print(f"     docker compose -p t-{tid} -f deploy/beta/app.yml --env-file testers/{tid}/env up -d --build")
    print("3. Tell the proxy about their address:")
    print("     docker compose -f deploy/beta/proxy.yml exec proxy caddy reload --config /etc/caddy/Caddyfile")
    print("4. Get their one-time setup code:")
    print(f"     docker compose -p t-{tid} -f deploy/beta/app.yml --env-file testers/{tid}/env logs app | grep 'setup code'")
    print("Send the address and the setup code to the tester separately.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
