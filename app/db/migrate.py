from __future__ import annotations

from pathlib import Path

from app.db.conn import get_direct_conn

SQL_DIR = Path(__file__).resolve().parents[2] / "sql"

INIT_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);
"""


def migrate(sql_dir: Path = SQL_DIR) -> list[str]:
    """Apply sql/*.sql files in sorted order using the direct (unpooled) connection."""
    sql_files = sorted(sql_dir.glob("*.sql")) if sql_dir.exists() else []
    applied_now: list[str] = []

    with get_direct_conn() as conn:
        with conn.transaction():
            conn.execute(INIT_MIGRATIONS_SQL)

        rows = conn.execute("SELECT filename FROM schema_migrations").fetchall()
        already_applied = {row["filename"] for row in rows}

        for path in sql_files:
            if path.name in already_applied:
                continue
            sql = path.read_text(encoding="utf-8")
            with conn.transaction():
                conn.execute(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (filename) VALUES (%s)",
                    (path.name,),
                )
            applied_now.append(path.name)

    return applied_now


def main() -> None:
    applied = migrate()
    if not applied:
        print("nothing to apply")
        return
    for name in applied:
        print(f"applied {name}")


if __name__ == "__main__":
    main()
