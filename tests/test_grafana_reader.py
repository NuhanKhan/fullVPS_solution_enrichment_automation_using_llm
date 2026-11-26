import os
import unittest

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import InsufficientPrivilege, OperationalError
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.grafana_reader import ensure_reader, reader_password
from enrichment.run_lock import acquire_run_lock, release_run_lock

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

# A role of its own: the real grafana_reader is a server-wide object and is never touched here.
TEST_ROLE = "grafana_reader_test"

FIRST_PASSWORD = "first-reader-password"
SECOND_PASSWORD = "second-reader-password"

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, reading_lookups, readings, tool_costs, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

TABLES = ["runs", "jobs", "job_steps", "extracts", "ocr_texts", "matches", "readings",
          "reading_lookups", "tool_costs", "spending_limits", "spending_reservations"]

VIEWS = ["v_runs", "v_jobs", "v_steps", "v_spend", "v_job_experts", "v_month"]

ROLE_CONNECTION_LIMIT = 5


def url_for_role(url: str, role: str, password: str) -> str:
    """The same database as url, logging in as the role."""

    params = conninfo_to_dict(url)
    params["user"] = role
    params["password"] = password
    return make_conninfo(**params)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestGrafanaReader(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        self.drop_role()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def tearDown(self):
        self.drop_role()

    def drop_role(self):
        """Remove the test role and everything granted to it, before and after each test."""

        with self.pool.connection() as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (TEST_ROLE,)
            ).fetchone()
            if exists is None:
                return
            conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(TEST_ROLE)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(TEST_ROLE)))

    def reader_url(self, password: str = FIRST_PASSWORD) -> str:
        return url_for_role(TEST_DATABASE_URL, TEST_ROLE, password)

    def add_run(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, status) "
                "VALUES ('sheet', 'Input', 'Output', 'expert', 'running') RETURNING id"
            ).fetchone()[0]

    def test_reader_role_sees_live_runs(self):
        run_id = self.add_run()
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)
        created, error = ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)

        with psycopg.connect(self.reader_url()) as conn:
            row = conn.execute(
                "SELECT live, state FROM v_runs WHERE run_id = %s", (run_id,)
            ).fetchone()

        self.assertEqual(row, (True, "running"))

    def test_reader_can_read_each_view(self):
        created, error = ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)

        with psycopg.connect(self.reader_url()) as conn:
            for view in VIEWS:
                rows = conn.execute(f"SELECT * FROM {view}").fetchall()
                if view == "v_month":
                    self.assertEqual(len(rows), 1, "v_month holds this month and the limits")
                    continue
                self.assertEqual(rows, [], f"{view} should answer with no rows")

    def test_reader_can_read_the_new_columns(self):
        run_id = self.add_run()
        with self.pool.connection() as conn:
            job_id = conn.execute(
                "INSERT INTO jobs (run_id, row_index, status) VALUES (%s, 2, 'done') RETURNING id",
                (run_id,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail, provider, tokens_in, tokens_out, tokens_reasoning) "
                "VALUES (%s, %s, 1, 'extract', 'ok', now(), 900, 0.01, '', 'CoreWeave', 1200, 300, 40)",
                (run_id, job_id),
            )
        created, error = ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)

        with psycopg.connect(self.reader_url()) as conn:
            row = conn.execute(
                "SELECT provider, tokens_in, tokens_out, tokens_reasoning FROM v_steps"
            ).fetchone()

        self.assertEqual(row, ("CoreWeave", 1200, 300, 40))

    def test_reader_cannot_read_any_table(self):
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            for table in TABLES:
                with self.assertRaises(InsufficientPrivilege, msg=f"{table} must not be readable"):
                    conn.execute(f"SELECT * FROM {table}").fetchall()
                conn.rollback()

    def test_reader_keeps_its_views_when_the_schema_is_applied_again(self):
        # Applying the schema drops and creates the views, which drops every grant on them
        created, error = ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        with psycopg.connect(self.reader_url()) as conn:
            for view in VIEWS:
                with self.subTest(view=view):
                    conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(view)))
        for table in TABLES + ["v_run_live"]:
            with self.subTest(table=table), psycopg.connect(self.reader_url()) as conn, \
                    self.assertRaises(InsufficientPrivilege):
                conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))

    def test_role_that_could_read_only_one_view_gets_only_that_one_back(self):
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        with self.pool.connection() as conn:
            conn.execute(sql.SQL("REVOKE SELECT ON v_jobs, v_steps, v_spend FROM {}").format(sql.Identifier(TEST_ROLE)))

        apply_schema(self.pool)

        with psycopg.connect(self.reader_url()) as conn:
            conn.execute("SELECT count(*) FROM v_runs")
        with psycopg.connect(self.reader_url()) as conn, self.assertRaises(InsufficientPrivilege):
            conn.execute("SELECT count(*) FROM v_jobs")

    def test_grafana_reader_cannot_read_matches(self):
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO matches (url, version, matches, dropped) "
                "VALUES ('https://example.com/a.pdf', 'abc123def456', '[]', '{}')"
            )
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT * FROM matches").fetchall()
            conn.rollback()

    def test_grafana_reader_cannot_read_readings(self):
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO readings (url, version, reading) "
                "VALUES ('https://example.com/a.pdf', 'abc123def456', '{\"summary\": \"text\"}')"
            )
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT * FROM readings").fetchall()
            conn.rollback()

    def test_grafana_reader_cannot_read_reading_lookups(self):
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO reading_lookups (url, first_name, last_name, search_query, email) "
                "VALUES ('https://example.com/a.pdf', 'ana', 'ruiz', 'find ana', 'ana@example.test')"
            )
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT * FROM reading_lookups").fetchall()
            conn.rollback()

    def test_reader_cannot_write(self):
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            with self.assertRaises(psycopg.Error):
                conn.execute(
                    "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, status) "
                    "VALUES ('sheet', 'Input', 'Output', 'expert', 'running')"
                )
            conn.rollback()

        with self.pool.connection() as conn:
            count = conn.execute("SELECT count(*) FROM runs").fetchone()[0]
        self.assertEqual(count, 0)

    def test_running_it_twice_works_and_changes_the_password(self):
        first, error = ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(first)
        with psycopg.connect(self.reader_url(FIRST_PASSWORD)) as conn:
            conn.execute("SELECT count(*) FROM v_runs").fetchone()

        second, error = ensure_reader(self.pool, TEST_ROLE, SECOND_PASSWORD)

        self.assertIsNone(error)
        self.assertTrue(second)
        with psycopg.connect(self.reader_url(SECOND_PASSWORD)) as conn:
            conn.execute("SELECT count(*) FROM v_runs").fetchone()
        with self.assertRaises(OperationalError):
            psycopg.connect(self.reader_url(FIRST_PASSWORD))

    def test_reader_role_is_read_only_with_limits(self):
        ensure_reader(self.pool, TEST_ROLE, FIRST_PASSWORD)

        with psycopg.connect(self.reader_url()) as conn:
            read_only = conn.execute("SHOW default_transaction_read_only").fetchone()[0]
            timeout = conn.execute("SHOW statement_timeout").fetchone()[0]
        with self.pool.connection() as conn:
            limit = conn.execute(
                "SELECT rolconnlimit FROM pg_roles WHERE rolname = %s", (TEST_ROLE,)
            ).fetchone()[0]

        self.assertEqual(read_only, "on")
        self.assertEqual(timeout, "15s")
        self.assertEqual(limit, ROLE_CONNECTION_LIMIT)

    def test_missing_password_is_a_loud_error(self):
        error = reader_password(None)[1]
        blank_error = reader_password("  ")[1]

        self.assertIsNotNone(error)
        self.assertTrue(error.startswith("grafana-reader: "))
        self.assertIn("GRAFANA_DB_PASSWORD", error)
        self.assertEqual(blank_error, error)

    def test_reader_password_is_returned_when_set(self):
        password, error = reader_password(FIRST_PASSWORD)

        self.assertIsNone(error)
        self.assertEqual(password, FIRST_PASSWORD)


if __name__ == "__main__":
    unittest.main()
