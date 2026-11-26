"""Reset the sign-in password from the machine the app runs on.

For when the password is forgotten - being able to run commands on the
server is the proof of ownership here.

    python -m app.auth reset-password

Docker:   docker compose exec app python -m app.auth reset-password
Windows:  in the backend folder,  ..\\.venv\\Scripts\\python -m app.auth reset-password

Every browser is signed out afterwards. Your records are not touched.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from app.auth.passwords import problem_with
from app.auth.store import AuthStore
from app.storage.db import database_target


def reset_password(store: AuthStore, new_password: str) -> str | None:
    """Returns a problem to show, or None when the password was changed."""
    found = store.get_user()
    if found is None:
        return "No sign-in has been created yet. Open the app in a browser to create one."
    problem = problem_with(new_password)
    if problem:
        return problem
    user, _ = found
    store.set_password(user.id, new_password)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.auth")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reset-password", help="set a new sign-in password and sign out every browser")
    parser.parse_args(argv)

    store = AuthStore(database_target())
    found = store.get_user()
    if found is None:
        print("No sign-in has been created yet. Open the app in a browser to create one.")
        return 1

    print(f"Setting a new password for '{found[0].username}'.")
    first = getpass.getpass("New password: ")
    if getpass.getpass("Type it again: ") != first:
        print("Those didn't match. Nothing was changed.")
        return 1
    problem = reset_password(store, first)
    if problem:
        print(f"{problem} Nothing was changed.")
        return 1
    print("Done. Every browser has been signed out; sign in again with the new password.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
