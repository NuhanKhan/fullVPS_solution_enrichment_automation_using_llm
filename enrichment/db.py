from pathlib import Path

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import (
    DATABASE_URL,
    DB_POOL_SIZE,
    MONTHLY_ALERT_USD,
    MONTHLY_STOP_USD,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# The defaults live in config.py only. apply_schema stores them when the table is empty; a stored
# row always wins, so applying the schema again never changes what the user set.
DEFAULT_LIMITS_SQL = (
    "INSERT INTO spending_limits (id, alert_usd, stop_usd) VALUES (1, %s, %s) "
    "ON CONFLICT (id) DO NOTHING"
)

LIST_TABLES_SQL = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
    "ORDER BY table_name"
)


def get_db_pool() -> ConnectionPool:
    pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=DB_POOL_SIZE, open=False)
    pool.open()
    return pool


# The schema drops and creates the views, which drops every grant on them. Without putting the
# grants back, Grafana stops working until db_tool.py grafana-reader is run (2026-11-24).
VIEW_GRANTS_SQL = (
    "SELECT table_name, grantee FROM information_schema.role_table_grants "
    "WHERE table_schema = 'public' AND privilege_type = 'SELECT' AND grantee NOT IN (current_user, 'PUBLIC') "
    "AND table_name IN (SELECT viewname FROM pg_views WHERE schemaname = 'public')"
)


def apply_schema(pool: ConnectionPool) -> tuple[bool | None, str | None]:
    try:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"db: read schema.sql: {exc}"

    try:
        with pool.connection() as conn:
            grants = conn.execute(VIEW_GRANTS_SQL).fetchall()
            conn.execute(schema_sql)
            conn.execute(DEFAULT_LIMITS_SQL, (MONTHLY_ALERT_USD, MONTHLY_STOP_USD))
            for view, role in grants:
                conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(view), sql.Identifier(role)))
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
