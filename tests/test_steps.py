import os
import unittest
from datetime import UTC, datetime

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.job_queue import add_jobs, claim_job, create_run
from enrichment.steps import NoSteps, StepRecorder, clean_detail

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 0.5  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

STARTED_AT = datetime(2026, 11, 24, 9, 30, 0, tzinfo=UTC)
LONG_DETAIL_CHARS = 200


class TestCleanDetail(unittest.TestCase):

    def test_detail_is_one_line(self):
        self.assertEqual(clean_detail("first line\nsecond\tline"), "first line second line")

    def test_detail_is_trimmed(self):
        self.assertEqual(clean_detail("  spaced out  "), "spaced out")

    def test_detail_is_at_most_200_characters(self):
        cleaned = clean_detail("x" * 500)

        self.assertEqual(len(cleaned), LONG_DETAIL_CHARS)
        self.assertEqual(cleaned, "x" * LONG_DETAIL_CHARS)

    def test_email_address_in_a_detail_is_removed(self):
        cleaned = clean_detail("lookup sent to ana@ruizlaw.com, done")

        self.assertNotIn("ana@ruizlaw.com", cleaned)
        self.assertEqual(cleaned, "lookup sent to <email>, done")

    def test_every_email_shape_in_a_detail_is_removed(self):
        cleaned = clean_detail("wrote to A.Ruiz+intake@sub.firm.co.uk and b@c.ie")

        self.assertNotIn("A.Ruiz+intake@sub.firm.co.uk", cleaned)
        self.assertNotIn("b@c.ie", cleaned)
        self.assertEqual(cleaned, "wrote to <email> and <email>")


class TestNoSteps(unittest.TestCase):

    def test_no_steps_does_nothing(self):
        steps = NoSteps()

        result = steps.record("download", "ok", STARTED_AT, 10, 0.0, "1,204 KB")

        self.assertIsNone(result)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestStepRecorder(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

        run_id, error = create_run(self.pool, "sheet", "Input", "Output", "expert", {})
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, [{"row_index": 2, "link": "https://example.com/a.pdf"}])
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        self.run_id = job["run_id"]
        self.job_id = job["id"]
        self.attempt = job["attempt"]

    def tearDown(self):
        self.pool.close()

    def stored_steps(self) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT run_id, job_id, attempt, step, status, started_at, duration_ms, cost, detail "
                "FROM job_steps WHERE job_id = %s ORDER BY id",
                (self.job_id,),
            ).fetchall()

    def stored_meta(self) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT provider, tokens_in, tokens_out, tokens_reasoning "
                "FROM job_steps WHERE job_id = %s ORDER BY id",
                (self.job_id,),
            ).fetchall()

    def test_step_is_written_when_recorded(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("download", "ok", STARTED_AT, 1200, 0.0, "1,204 KB")

        rows = self.stored_steps()
        self.assertEqual(len(rows), 1)
        run_id, job_id, attempt, step, status, started_at, duration_ms, cost, detail = rows[0]
        self.assertEqual(run_id, self.run_id)
        self.assertEqual(job_id, self.job_id)
        self.assertEqual(attempt, self.attempt)
        self.assertEqual(step, "download")
        self.assertEqual(status, "ok")
        self.assertEqual(started_at, STARTED_AT)
        self.assertEqual(duration_ms, 1200)
        self.assertEqual(float(cost), 0.0)
        self.assertEqual(detail, "1,204 KB")

    def test_paid_step_is_written_with_its_cost(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("extract", "ok", STARTED_AT, 900, 0.0123, "strong_fit, 2 attorneys")

        rows = self.stored_steps()
        self.assertAlmostEqual(float(rows[0][7]), 0.0123)
        self.assertEqual(rows[0][8], "strong_fit, 2 attorneys")

    def test_extract_step_records_provider_and_tokens(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("extract", "ok", STARTED_AT, 900, 0.0123, "strong_fit, 2 attorneys",
                        meta={"provider": "CoreWeave", "tokens_in": 1200, "tokens_out": 300,
                              "tokens_reasoning": 40})

        self.assertEqual(self.stored_meta(), [("CoreWeave", 1200, 300, 40)])

    def test_failed_extract_records_provider_and_tokens(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("extract", "failed", STARTED_AT, 900, 0.0123, "llm: no choices",
                        meta={"provider": "InferenceNet", "tokens_in": 1100, "tokens_out": 0,
                              "tokens_reasoning": 0})

        self.assertEqual(self.stored_meta(), [("InferenceNet", 1100, 0, 0)])

    def test_lookup_step_records_provider_and_tokens(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("email_lookup", "ok", STARTED_AT, 400, 0.005, "found, domain matches firm",
                        meta={"provider": "Perplexity", "tokens_in": 80, "tokens_out": 20,
                              "tokens_reasoning": 0})

        self.assertEqual(self.stored_meta(), [("Perplexity", 80, 20, 0)])

    def test_other_steps_have_no_provider(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)

        recorder.record("download", "ok", STARTED_AT, 1200, 0.0, "1,204 KB")

        self.assertEqual(self.stored_meta(), [("", 0, 0, 0)])

    def test_new_columns_on_an_old_database_keep_rows(self):
        with self.pool.connection() as conn:
            for column in ("provider", "tokens_in", "tokens_out", "tokens_reasoning"):
                conn.execute(f"ALTER TABLE job_steps DROP COLUMN {column} CASCADE")
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail) VALUES (%s, %s, %s, 'extract', 'ok', %s, 900, 0.01, 'old row')",
                (self.run_id, self.job_id, self.attempt, STARTED_AT),
            )

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        self.assertEqual(self.stored_steps()[0][8], "old row")
        self.assertEqual(self.stored_meta(), [("", 0, 0, 0)])

    def test_schema_twice(self):
        recorder = StepRecorder(self.pool, self.run_id, self.job_id, self.attempt)
        recorder.record("extract", "ok", STARTED_AT, 900, 0.01, "not_fit, 0 attorneys",
                        meta={"provider": "CoreWeave", "tokens_in": 10, "tokens_out": 5,
                              "tokens_reasoning": 0})

        first, first_error = apply_schema(self.pool)
        second, second_error = apply_schema(self.pool)

        self.assertIsNone(first_error)
        self.assertIsNone(second_error)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(self.stored_meta(), [("CoreWeave", 10, 5, 0)])
        with self.pool.connection() as conn:
            count = conn.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'job_steps' AND column_name = 'provider'"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_database_error_is_swallowed_with_a_warning(self):
        recorder = StepRecorder(self.pool, 999999, 999999, 1)

        with self.assertLogs(level="WARNING") as captured:
            result = recorder.record("cache", "skipped", STARTED_AT, 1, 0.0, "no saved answer")

        self.assertIsNone(result)
        self.assertIn("not recorded", "\n".join(captured.output))
        with self.pool.connection() as conn:
            count = conn.execute("SELECT count(*) FROM job_steps").fetchone()[0]
        self.assertEqual(count, 0)

    def test_pool_timeout_is_swallowed_with_a_warning(self):
        bad_pool = ConnectionPool(BAD_DB_URL, min_size=0, max_size=1, timeout=BAD_DB_TIMEOUT, open=False)
        bad_pool.open()
        self.addCleanup(bad_pool.close)
        recorder = StepRecorder(bad_pool, 1, 1, 1)

        with self.assertLogs(level="WARNING") as captured:
            result = recorder.record("cache", "skipped", STARTED_AT, 1, 0.0, "no saved answer")

        self.assertIsNone(result)
        self.assertIn("not recorded", "\n".join(captured.output))
