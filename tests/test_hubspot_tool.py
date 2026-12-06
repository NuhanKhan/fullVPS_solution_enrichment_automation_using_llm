import logging
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.hubspot_copy import report
from hubspot_tool import main, run_copy

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, hubspot_experts, "
    "smartlead_emails, smartlead_leads, smartlead_progress, smartlead_campaigns, "
    "smartlead_categories, job_steps, jobs, runs, ocr_texts, extracts, matches, readings, "
    "reading_lookups, match_checks, tool_costs CASCADE"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCopyWithoutKey(unittest.TestCase):

    def test_copy_without_key_fails_loudly(self):
        with self.assertLogs(level="ERROR") as captured, self.assertRaises(SystemExit) as raised:
            run_copy(None, "")

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("HUBSPOT_SERVICE_KEY", "\n".join(captured.output))


class TestMain(unittest.TestCase):

    def test_main_sets_urllib3_to_error(self):
        logging.getLogger("urllib3").setLevel(logging.DEBUG)
        with patch("hubspot_tool.get_db_pool") as get_pool, \
                patch("hubspot_tool.run_report") as run_report, \
                patch.object(sys, "argv", ["hubspot_tool.py", "report"]):
            main()

        self.assertEqual(logging.getLogger("urllib3").level, logging.ERROR)
        run_report.assert_called_once_with(get_pool.return_value)


class TestConfigWithoutKey(unittest.TestCase):

    def test_config_imports_without_the_key(self):
        env = dict(os.environ)
        # Empty, not removed: a removed key would be read again from the developer's own .env
        env["HUBSPOT_SERVICE_KEY"] = ""
        env.update({
            "OPENROUTER_API_KEY": "test-openrouter",
            "MISTRAL_API_KEY": "test-mistral",
            "GOOGLE_SERVICE_ACCOUNT_JSON": "test-service-account.json",
            "DATABASE_URL": "postgresql://nobody:nothing@127.0.0.1:1/nothing",
        })

        result = subprocess.run(
            [sys.executable, "-c", "import enrichment.config"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestReport(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def add_row(self, conn, contact_id: int, **values) -> None:
        columns = ", ".join(values)
        placeholders = ", ".join(["%s"] * len(values))
        conn.execute(
            f"INSERT INTO hubspot_experts (contact_id, {columns}) VALUES (%s, {placeholders})",
            (contact_id, *values.values()),
        )

    def test_report_counts(self):
        with self.pool.connection() as conn:
            self.add_row(
                conn, 1,
                contact_type="corporate", lifecycle_stage="lead", email="a@example.com",
                expert_bio="bio", cv=None, signs=["expert_type", "bio", "retainer"],
                copied_at="2026-01-01T00:00:00Z",
            )
            self.add_row(
                conn, 2,
                contact_type=None, lifecycle_stage=None, email=None,
                expert_bio=None, cv="cv text", signs=["cv"],
                copied_at="2026-01-02T00:00:00Z", gone_at="2026-02-01T00:00:00Z",
            )
            self.add_row(
                conn, 3,
                contact_type=None, lifecycle_stage="lead", email=None,
                expert_bio=None, cv=None, signs=[],
                copied_at="2026-01-03T00:00:00Z",
            )

        counts, error = report(self.pool)

        self.assertIsNone(error)
        self.assertEqual(counts["experts"], 2)
        self.assertEqual(counts["gone"], 1)
        self.assertEqual(counts["signs"], {
            "expert_type": 1,
            "bio": 1,
            "cv": 0,
            "hourly_rate": 0,
            "referral_fee": 0,
            "retainer": 1,
        })
        self.assertEqual(counts["no_contact_type"], 1)
        self.assertEqual(counts["by_contact_type"], {"corporate": 1, "": 1})
        self.assertEqual(counts["by_lifecycle_stage"], {"lead": 2})
        self.assertEqual(counts["with_email"], 1)
        self.assertEqual(counts["with_bio"], 1)
        self.assertEqual(counts["with_cv"], 0)
        self.assertEqual(str(counts["last_copied_at"])[:10], "2026-01-03")


if __name__ == "__main__":
    unittest.main()
