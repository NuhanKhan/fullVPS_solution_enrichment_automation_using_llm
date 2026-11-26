import os
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.store import record_tool_cost

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, match_checks, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestToolCosts(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=2, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        _, error = apply_schema(self.pool)
        self.assertIsNone(error)

    def rows(self, sql: str) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql).fetchall()

    def test_paid_call_is_recorded(self):
        record_tool_cost(self.pool, "matchmaker jev", 0.0004, True)
        record_tool_cost(self.pool, "matchmaker deepseek", 0.005, False)

        rows = self.rows("SELECT tool, cost::float, ok FROM tool_costs ORDER BY id")
        self.assertEqual(rows, [("matchmaker jev", 0.0004, True), ("matchmaker deepseek", 0.005, False)])

    def test_free_call_is_not_recorded(self):
        record_tool_cost(self.pool, "matchmaker jev", 0.0, True)

        self.assertEqual(self.rows("SELECT count(*) FROM tool_costs"), [(0,)])

    def test_database_error_is_a_warning_and_never_stops_the_run(self):
        with patch("enrichment.store.RECORD_TOOL_COST_SQL", "INSERT INTO nowhere VALUES (%s, %s, %s)"), \
                self.assertLogs(level="WARNING") as captured:
            record_tool_cost(self.pool, "matchmaker jev", 0.0004, True)

        self.assertIn("0.0004", "\n".join(captured.output))

    def test_spend_view_holds_complaint_steps_and_tools(self):
        with self.pool.connection() as conn:
            run_id = conn.execute("INSERT INTO runs (expert, status) VALUES ('e', 'finished') RETURNING id").fetchone()[0]
            job_id = conn.execute("INSERT INTO jobs (run_id, row_index, status, input_row) VALUES (%s, 2, 'done', '{}') "
                                  "RETURNING id", (run_id,)).fetchone()[0]
            conn.execute("INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, duration_ms, cost, detail) "
                         "VALUES (%s, %s, 1, 'extract', 'ok', now() - interval '1 hour', 60000, 0.02, '')", (run_id, job_id))
        record_tool_cost(self.pool, "matchmaker jev", 0.0004, True)

        rows = self.rows("SELECT source, cost::float FROM v_spend ORDER BY cost DESC")
        self.assertEqual(rows, [("run", 0.02), ("matchmaker jev", 0.0004)])
        # The time is when the call ended: one hour ago plus its minute
        minutes = self.rows("SELECT round(extract(epoch FROM now() - spent_at) / 60) FROM v_spend WHERE source = 'run'")
        self.assertEqual(int(minutes[0][0]), 59)
