"""Looking inside the database from a test, on SQLite or Postgres alike."""

from app.storage.db import Database
from app.storage.schema import TABLE_COLUMNS


def dump_text(target: str) -> str:
    """Every stored value as one string, for "this must not appear" checks."""
    db = Database(target)
    present = set(db.tables())
    lines = []
    with db.connect() as conn:
        for table in [*TABLE_COLUMNS, "schema_meta"]:
            if table not in present:
                continue
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                lines.append(f"{table}: " + " | ".join(str(v) for v in row))
    return "\n".join(lines)


def execute(target: str, sql: str, params=()) -> list:
    with Database(target).connect() as conn:
        cur = conn.execute(sql, params)
        try:
            return cur.fetchall()
        except Exception:  # statements that return no rows
            return []
