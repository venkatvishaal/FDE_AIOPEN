"""Copy every table from one Postgres database to another, for example Neon to Supabase.

Stop the app first, so nothing is written while the copy runs:

    OLD_DATABASE_URL=...  the database to copy from (only read)
    DATABASE_URL_UNPOOLED=...  the new database
    python -m app.tools.copy_db
"""

from __future__ import annotations

import os

import psycopg
from psycopg import sql

from app.config import get_settings
from app.db.migrate import migrate

# Parents before children, because of the foreign keys.
TABLES = (
    "ndr",
    "pii_vault",
    "conversation",
    "message",
    "action_intent",
    "opt_out",
    "audit_log",
    "llm_cache",
    "llm_usage",
    "replay_run",
)


def _count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()
    return int(row[0]) if row else 0


def copy_all(old_url: str, new_url: str) -> dict[str, int]:
    """Copy all rows in one transaction. Refuses to run if the new database has any."""
    counts: dict[str, int] = {}
    with psycopg.connect(old_url) as old, psycopg.connect(new_url) as new:
        old.read_only = True
        old.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        for table in TABLES:
            if _count(new, table):
                raise SystemExit(f"Stopped, nothing copied: {table} in the new database has rows.")
        for table in TABLES:
            name = sql.Identifier(table)
            columns = [
                r[0]
                for r in old.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position
                    """,
                    (table,),
                ).fetchall()
            ]
            cols = sql.SQL(", ").join(map(sql.Identifier, columns))
            read = sql.SQL("COPY {} ({}) TO STDOUT").format(name, cols)
            write = sql.SQL("COPY {} ({}) FROM STDIN").format(name, cols)
            with old.cursor().copy(read) as src, new.cursor().copy(write) as dst:
                for block in src:
                    dst.write(block)
            counts[table] = _count(new, table)
            if counts[table] != _count(old, table):
                raise SystemExit(f"Stopped, nothing copied: row counts differ for {table}.")
        for table, column in (("audit_log", "seq"), ("llm_usage", "id")):
            # Without this the next insert would reuse a copied number and fail.
            new.execute(
                sql.SQL(
                    "SELECT setval(pg_get_serial_sequence({}, {}), "
                    "(SELECT coalesce(max({}), 0) + 1 FROM {}), false)"
                ).format(
                    sql.Literal(table),
                    sql.Literal(column),
                    sql.Identifier(column),
                    sql.Identifier(table),
                )
            )
    return counts


def main() -> None:
    old_url = os.environ.get("OLD_DATABASE_URL", "")
    new_url = get_settings().DATABASE_URL_UNPOOLED
    if not old_url or not new_url:
        raise SystemExit("Set OLD_DATABASE_URL and DATABASE_URL_UNPOOLED first.")
    if old_url == new_url:
        raise SystemExit("Both URLs point to the same database.")
    migrate()
    for table, count in copy_all(old_url, new_url).items():
        print(f"{table}: {count} rows copied")


if __name__ == "__main__":
    main()
