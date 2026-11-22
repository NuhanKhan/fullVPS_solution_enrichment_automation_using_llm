from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import DATABASE_URL, DB_POOL_SIZE

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

LIST_TABLES_SQL = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
    "ORDER BY table_name"
)


def get_db_pool() -> ConnectionPool:
    pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=DB_POOL_SIZE, open=False)
    pool.open()
    return pool


def apply_schema(pool: ConnectionPool) -> tuple[bool | None, str | None]:
    try:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"db: read schema.sql: {exc}"

    try:
        with pool.connection() as conn:
            conn.execute(schema_sql)
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: apply schema: {exc}"
    return True, None


def list_tables(pool: ConnectionPool) -> tuple[list[str] | None, str | None]:
    try:
        with pool.connection() as conn:
            rows = conn.execute(LIST_TABLES_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: list tables: {exc}"
    return [row[0] for row in rows], None
