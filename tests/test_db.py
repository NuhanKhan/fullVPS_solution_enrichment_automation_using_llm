import os
import unittest

from psycopg.errors import UniqueViolation
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema, list_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 1  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS jobs, runs, ocr_texts, extracts CASCADE"

SCHEMA_TABLES = {"extracts", "ocr_texts", "runs", "jobs"}


def table_names(pool: ConnectionPool) -> set[str]:
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        ).fetchall()
    return {row[0] for row in rows}


def column_names(pool: ConnectionPool, table: str) -> list[str]:
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s "
            "ORDER BY ordinal_position",
            (table,),
        ).fetchall()
    return [row[0] for row in rows]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestApplySchema(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)

    def tearDown(self):
        self.pool.close()

    def test_apply_schema_creates_the_four_tables(self):
        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        self.assertEqual(table_names(self.pool), SCHEMA_TABLES)

    def test_apply_schema_twice_is_harmless(self):
        first, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(first)

        second, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(second)
        self.assertEqual(table_names(self.pool), SCHEMA_TABLES)

    def test_extracts_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "extracts")

        self.assertEqual(columns, [
            "expert", "url", "prompt_version", "source", "cost", "email_lookup",
            "extract", "created_at", "used_at",
        ])

    def test_apply_schema_then_list_tables_names_the_four_tables(self):
        apply_schema(self.pool)

        tables, error = list_tables(self.pool)

        self.assertIsNone(error)
        self.assertEqual(tables, ["extracts", "jobs", "ocr_texts", "runs"])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestJobsConstraint(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_jobs_row_index_is_unique_within_a_run(self):
        with self.pool.connection() as conn:
            run_id = conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, status) "
                "VALUES ('sheet', 'Input', 'Output', 'expert', 'running') RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row) VALUES (%s, %s, %s)",
                (run_id, 2, "{}"),
            )

        with self.assertRaises(UniqueViolation), self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row) VALUES (%s, %s, %s)",
                (run_id, 2, "{}"),
            )


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestApplySchemaErrors(unittest.TestCase):

    def test_apply_schema_returns_db_error_for_bad_url(self):
        bad_pool = ConnectionPool(BAD_DB_URL, min_size=0, max_size=1, timeout=BAD_DB_TIMEOUT, open=False)
        bad_pool.open()
        try:
            applied, error = apply_schema(bad_pool)
        finally:
            bad_pool.close()

        self.assertIsNone(applied)
        self.assertTrue(error.startswith("db: "))
