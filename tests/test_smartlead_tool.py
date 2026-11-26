import logging
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.smartlead_copy import report
from smartlead_tool import main, run_copy

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, smartlead_emails, smartlead_leads, smartlead_progress, "
    "smartlead_campaigns, smartlead_categories, job_steps, jobs, runs, ocr_texts, extracts CASCADE"
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCopyWithoutKey(unittest.TestCase):

    def test_copy_without_key_fails_loudly(self):
        with self.assertLogs(level="ERROR") as captured, self.assertRaises(SystemExit) as raised:
            run_copy(None, "")

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("SMARTLEAD_API_KEY", "\n".join(captured.output))


class TestMainPassesItsOptions(unittest.TestCase):

    def run_main(self, *arguments: str) -> tuple:
        summary = {"campaigns": 0, "skipped": 0, "leads": 0, "emails": 0, "failed": 0}
        with patch("smartlead_tool.copy_all", return_value=(summary, None)) as copy, \
                patch("smartlead_tool.get_db_pool"), \
                patch("smartlead_tool.SMARTLEAD_API_KEY", "test-key"), \
                patch.object(sys, "argv", ["smartlead_tool.py", *arguments]):
            main()
        return copy.call_args.args[2:]

    def test_plain_copy_takes_every_campaign_and_does_not_refresh(self):
        self.assertEqual(self.run_main("copy"), (None, False))

    def test_campaigns_and_refresh_are_passed_on(self):
        self.assertEqual(self.run_main("copy", "--campaign", "3", "--campaign", "5", "--refresh"), ([3, 5], True))

    def test_urllib3_is_kept_quiet(self):
        logging.getLogger("urllib3").setLevel(logging.DEBUG)

        self.run_main("copy")

        self.assertEqual(logging.getLogger("urllib3").level, logging.ERROR)


class TestConfigWithoutKey(unittest.TestCase):

    def test_config_imports_without_the_key(self):
        env = dict(os.environ)
        # Empty, not removed: a removed key would be read again from the developer's own .env
        env["SMARTLEAD_API_KEY"] = ""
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

    def add_row(self, conn, table: str, columns: str, values: tuple) -> None:
        placeholders = ", ".join(["%s"] * len(values))
        conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", values)

    def test_report_counts(self):
        with self.pool.connection() as conn:
            self.add_row(conn, "smartlead_campaigns", "id, name", (1, "done"))
            self.add_row(conn, "smartlead_campaigns", "id, name", (2, "waiting"))
            self.add_row(conn, "smartlead_progress", "campaign_id, emails_done_at", (1, "2026-01-01T00:00:00Z"))
            self.add_row(conn, "smartlead_progress", "campaign_id, error", (2, "smartlead: HTTP 500"))

            self.add_row(conn, "smartlead_leads", "map_id, campaign_id, email", (11, 1, "a@example.com"))
            self.add_row(conn, "smartlead_leads", "map_id, campaign_id, email", (12, 1, "a@example.com"))
            self.add_row(conn, "smartlead_leads", "map_id, campaign_id, email", (13, 1, "b@example.com"))

            self.add_row(conn, "smartlead_emails",
                         "stats_id, campaign_id, lead_email, lead_category, is_bounced, sender_bounce",
                         ("s1", 1, "a@example.com", "interested", True, True))
            self.add_row(conn, "smartlead_emails",
                         "stats_id, campaign_id, lead_email, lead_category, is_bounced, sender_bounce",
                         ("s2", 1, "b@example.com", "interested", True, False))
            self.add_row(conn, "smartlead_emails",
                         "stats_id, campaign_id, lead_email, lead_category, is_bounced, sender_bounce",
                         ("s3", 1, "c@example.com", None, False, False))

        counts, error = report(self.pool)

        self.assertIsNone(error)
        self.assertEqual(counts, {
            "campaigns": 2,
            "campaigns_done": 1,
            "campaigns_not_done": 1,
            "campaigns_with_error": 1,
            "leads": 3,
            "distinct_lead_emails": 2,
            "sent_emails": 3,
            "distinct_people_emailed": 3,
            "people_no_longer_in_leads": 1,
            "bounced": 2,
            "bounced_sender": 1,
            "bounced_other": 1,
            "emails_per_category": {"": 1, "interested": 2},
        })


if __name__ == "__main__":
    unittest.main()
