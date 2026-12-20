import os
import re
import unittest
from decimal import Decimal
from pathlib import Path

from psycopg.errors import UniqueViolation
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema, list_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 1  # seconds to wait before the pool gives up

DROP_TABLES = (
    "DROP TABLE IF EXISTS screenings, expert_contacts, hubspot_experts, spending_reservations, spending_limits, smartlead_emails, smartlead_leads, smartlead_progress, "
    "smartlead_campaigns, smartlead_categories, reading_lookups, readings, match_checks, matches, "
    "job_steps, jobs, runs, ocr_texts, extracts CASCADE"
)

SCHEMA_TABLES = {
    "extracts", "hubspot_experts", "expert_contacts", "ocr_texts", "matches", "match_checks", "reading_lookups", "readings", "runs",
    "jobs", "job_steps", "smartlead_campaigns", "smartlead_categories", "smartlead_leads",
    "smartlead_emails", "smartlead_progress", "tool_costs", "spending_limits",
    "spending_reservations", "screenings",
}

INSERT_STEP_SQL = (
    "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, duration_ms) "
    "VALUES (%s, %s, 1, %s, 'ok', now(), 1)"
)

# The schema before job_steps and jobs.attempts existed. A real database still has these tables.
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS extracts (
    expert text NOT NULL,
    url text NOT NULL,
    prompt_version text,
    source text,
    cost numeric,
    email_lookup boolean,
    extract jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (expert, url)
);
CREATE TABLE IF NOT EXISTS ocr_texts (
    url text PRIMARY KEY,
    text text,
    cost numeric,
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS runs (
    id bigserial PRIMARY KEY,
    sheet_id text,
    input_tab text,
    output_tab text,
    expert text,
    settings jsonb,
    status text CHECK (status IN ('running', 'finished', 'stopped')),
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS jobs (
    id bigserial PRIMARY KEY,
    run_id bigint REFERENCES runs (id),
    row_index int,
    input_row jsonb,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'working', 'done')),
    output_rows jsonb,
    cost numeric NOT NULL DEFAULT 0,
    error text,
    started_at timestamptz,
    finished_at timestamptz,
    UNIQUE (run_id, row_index)
);
CREATE INDEX IF NOT EXISTS jobs_run_id_status_idx ON jobs (run_id, status);
"""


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

    def test_apply_schema_creates_the_planned_tables(self):
        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        self.assertEqual(table_names(self.pool), SCHEMA_TABLES)

    def test_schema_can_be_applied_twice(self):
        first, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(first)

        second, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(second)
        self.assertEqual(table_names(self.pool), SCHEMA_TABLES)
        self.assertEqual(column_names(self.pool, "job_steps"), [
            "id", "run_id", "job_id", "attempt", "step", "status",
            "started_at", "duration_ms", "cost", "detail",
            "provider", "tokens_in", "tokens_out", "tokens_reasoning",
        ])

    def test_schema_applies_to_an_old_database_and_keeps_rows(self):
        with self.pool.connection() as conn:
            conn.execute(OLD_SCHEMA)
            run_id = conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, status) "
                "VALUES ('sheet', 'Input', 'Output', 'expert', 'running') RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row, status, cost) "
                "VALUES (%s, 2, %s, 'done', 0.5)",
                (run_id, "{}"),
            )

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        self.assertEqual(table_names(self.pool), SCHEMA_TABLES)
        with self.pool.connection() as conn:
            runs = conn.execute("SELECT id, expert, status FROM runs").fetchall()
            jobs = conn.execute(
                "SELECT run_id, row_index, status, cost, attempts FROM jobs"
            ).fetchall()
        self.assertEqual(runs, [(run_id, "expert", "running")])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0][:4], (run_id, 2, "done", Decimal("0.5")))
        self.assertEqual(jobs[0][4], 0)

    def test_job_steps_takes_every_step_name_the_code_records(self):
        # A step name the table refuses is only a warning in the log, so its cost would vanish.
        pattern = re.compile(r'\.record\(\s*"([a-z_]+)"')
        names = set()
        for path in Path("enrichment").glob("*.py"):
            names.update(pattern.findall(path.read_text(encoding="utf-8")))
        self.assertIn("extract", names)
        self.assertIn("match", names)
        apply_schema(self.pool)

        with self.pool.connection() as conn:
            run_id = conn.execute("INSERT INTO runs (status) VALUES ('running') RETURNING id").fetchone()[0]
            job_id = conn.execute(
                "INSERT INTO jobs (run_id, row_index) VALUES (%s, 2) RETURNING id", (run_id,)
            ).fetchone()[0]
            for name in sorted(names):
                with self.subTest(step=name), conn.transaction():
                    conn.execute(INSERT_STEP_SQL, (run_id, job_id, name))

    def test_old_step_rows_are_kept_and_new_names_are_allowed(self):
        apply_schema(self.pool)
        with self.pool.connection() as conn:
            conn.execute("ALTER TABLE job_steps DROP CONSTRAINT job_steps_step_check")
            conn.execute(
                "ALTER TABLE job_steps ADD CONSTRAINT job_steps_step_check CHECK "
                "(step IN ('cache', 'download', 'native_text', 'ocr', 'extract', 'email_lookup'))"
            )
            run_id = conn.execute("INSERT INTO runs (status) VALUES ('running') RETURNING id").fetchone()[0]
            job_id = conn.execute(
                "INSERT INTO jobs (run_id, row_index) VALUES (%s, 2) RETURNING id", (run_id,)
            ).fetchone()[0]
            conn.execute(INSERT_STEP_SQL, (run_id, job_id, "ocr"))

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        with self.pool.connection() as conn:
            conn.execute(INSERT_STEP_SQL, (run_id, job_id, "read"))
            steps = conn.execute("SELECT step FROM job_steps ORDER BY id").fetchall()
        self.assertEqual(steps, [("ocr",), ("read",)])

    def test_job_steps_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "job_steps")

        self.assertEqual(columns, [
            "id", "run_id", "job_id", "attempt", "step", "status",
            "started_at", "duration_ms", "cost", "detail",
            "provider", "tokens_in", "tokens_out", "tokens_reasoning",
        ])

    def test_extracts_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "extracts")

        self.assertEqual(columns, [
            "expert", "url", "prompt_version", "source", "cost", "email_lookup",
            "extract", "created_at", "used_at",
        ])

    def test_matches_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "matches")

        self.assertEqual(columns, [
            "url", "version", "matches", "dropped", "cost", "provider",
            "tokens_in", "tokens_out", "tokens_reasoning", "seconds", "created_at", "raw",
        ])

    def test_readings_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "readings")

        self.assertEqual(columns, [
            "url", "version", "reading", "cost", "provider", "tokens_in", "tokens_out",
            "tokens_reasoning", "seconds", "source", "created_at",
        ])

    def test_reading_lookups_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "reading_lookups")

        self.assertEqual(columns, [
            "url", "first_name", "last_name", "search_query", "email", "email_source", "email_check",
            "created_at",
        ])

    def test_screenings_has_exactly_the_planned_columns(self):
        apply_schema(self.pool)

        columns = column_names(self.pool, "screenings")

        self.assertEqual(columns, [
            "category", "radar_link", "version", "status", "kind", "input_row", "result", "flags",
            "raw_reply", "error", "cost", "provider", "tokens_in", "tokens_out", "tokens_reasoning",
            "seconds", "created_at",
        ])

    def test_apply_schema_then_list_tables_names_the_planned_tables(self):
        apply_schema(self.pool)

        tables, error = list_tables(self.pool)

        self.assertIsNone(error)
        self.assertEqual(tables, [
            "expert_contacts", "extracts", "hubspot_experts", "job_steps", "jobs",
            "match_checks", "matches", "ocr_texts",
            "reading_lookups", "readings", "runs", "screenings", "smartlead_campaigns", "smartlead_categories",
            "smartlead_emails", "smartlead_leads", "smartlead_progress", "spending_limits",
            "spending_reservations", "tool_costs",
        ])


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
