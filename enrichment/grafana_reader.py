"""The read-only PostgreSQL role that Grafana logs in with.

The role may read the three v_ views and nothing else; it cannot read a table, write, or change
the schema. The SQL is built with psycopg.sql, never with string formatting, because the role
name and the password arrive as text.
"""

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import (
    GRAFANA_READER_CONNECTION_LIMIT,
    GRAFANA_READER_STATEMENT_TIMEOUT,
)

GRAFANA_VIEWS = ("v_runs", "v_jobs", "v_steps", "v_spend", "v_job_experts", "v_month")

READER_PASSWORD_MISSING = "grafana-reader: GRAFANA_DB_PASSWORD is not set in .env"

ROLE_EXISTS_SQL = "SELECT 1 FROM pg_roles WHERE rolname = %s"

DATABASE_SQL = "SELECT current_database()"


def reader_password(value: str | None) -> tuple[str | None, str | None]:
    """The password from .env, or a loud error when it is missing or blank."""

    if value is None or not value.strip():
        return None, READER_PASSWORD_MISSING
    return value, None


def role_sql(role: str, password: str, exists: bool) -> sql.Composable:
    """Create the role, or update the password and the attributes of the existing one."""

    if exists:
        action = "ALTER ROLE {} WITH LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    else:
        action = "CREATE ROLE {} WITH LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    return sql.SQL(action).format(sql.Identifier(role), sql.Literal(password))


def role_statements(role: str, database: str) -> list[sql.Composable]:
    """Revoke everything, grant the three views, and pin the reader's limits."""

    role_name = sql.Identifier(role)
    database_name = sql.Identifier(database)
    views = sql.SQL(", ").join(sql.Identifier(view) for view in GRAFANA_VIEWS)
    return [
        sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(database_name, role_name),
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database_name, role_name),
        sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(role_name),
        sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_name),
        sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role_name),
        sql.SQL("GRANT SELECT ON {} TO {}").format(views, role_name),
        sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(role_name),
        sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
            role_name, sql.Literal(GRAFANA_READER_STATEMENT_TIMEOUT)),
        sql.SQL("ALTER ROLE {} CONNECTION LIMIT {}").format(
            role_name, sql.Literal(GRAFANA_READER_CONNECTION_LIMIT)),
    ]


def ensure_reader(pool: ConnectionPool, role: str, password: str) -> tuple[bool | None, str | None]:
    """Create the reader role, or bring it back to the same locked-down state. Safe to run again."""

    try:
        with pool.connection() as conn:
            exists = conn.execute(ROLE_EXISTS_SQL, (role,)).fetchone() is not None
            database = conn.execute(DATABASE_SQL).fetchone()[0]
            conn.execute(role_sql(role, password, exists))
            for statement in role_statements(role, database):
                conn.execute(statement)
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: grafana reader: {exc}"
    return True, None
