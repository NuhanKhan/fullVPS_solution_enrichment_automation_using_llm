import logging
import os
import subprocess
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import InsufficientPrivilege
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.expert_contacts import (
    link_expert,
    list_links,
    prompt_keys,
    unlink_expert,
)
from enrichment.grafana_reader import ensure_reader
from enrichment.hubspot_copy import report
from hubspot_tool import main, run_copy, run_links

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, expert_contacts, "
    "hubspot_experts, smartlead_emails, smartlead_leads, smartlead_progress, "
    "smartlead_campaigns, smartlead_categories, job_steps, jobs, runs, ocr_texts, extracts, "
    "matches, readings, reading_lookups, match_checks, tool_costs CASCADE"
)

REPO_ROOT = Path(__file__).resolve().parent.parent

TEST_ROLE = "grafana_reader_links_test"
TEST_PASSWORD = "links-reader-password"


def url_for_role(url: str, role: str, password: str) -> str:
    params = conninfo_to_dict(url)
    params["user"] = role
    params["password"] = password
    return make_conninfo(**params)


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


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestExpertContacts(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE,
                                   open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        self.drop_role()
        self.addCleanup(self.drop_role)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.keys = prompt_keys()

    def drop_role(self) -> None:
        with self.pool.connection() as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (TEST_ROLE,)).fetchone()
            if exists is None:
                return
            conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(TEST_ROLE)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(TEST_ROLE)))

    def reader_url(self) -> str:
        return url_for_role(TEST_DATABASE_URL, TEST_ROLE, TEST_PASSWORD)

    def add_contact(self, contact_id: int, active_retainer: bool = False,
                    gone: bool = False, name: str = "Ada Example",
                    email: str = "ada@example.test") -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO hubspot_experts (contact_id, first_name, email, active_retainer, "
                "gone_at) VALUES (%s, %s, %s, %s, %s)",
                (contact_id, name, email, active_retainer,
                 datetime(2026, 1, 1, tzinfo=UTC) if gone else None),
            )

    def link_row(self, expert: str) -> dict | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT contact_id, linked_at FROM expert_contacts WHERE expert = %s",
                (expert,)).fetchone()
        return None if row is None else {"contact_id": row[0], "linked_at": row[1]}

    def test_link_replaces_an_earlier_link(self):
        expert = self.keys[0]
        self.add_contact(1, active_retainer=True)
        self.add_contact(2, active_retainer=False)
        linked, error = link_expert(self.pool, expert, 1)
        self.assertIsNone(error)
        self.assertTrue(linked)
        with self.pool.connection() as conn:
            conn.execute("UPDATE expert_contacts SET linked_at = %s WHERE expert = %s",
                         (datetime(2020, 1, 1, tzinfo=UTC), expert))

        linked, error = link_expert(self.pool, expert, 2)

        self.assertIsNone(error)
        self.assertTrue(linked)
        row = self.link_row(expert)
        self.assertEqual(row["contact_id"], 2)
        self.assertGreater(row["linked_at"], datetime(2020, 1, 2, tzinfo=UTC))

    def test_link_refuses_an_unknown_expert(self):
        self.add_contact(1)

        linked, error = link_expert(self.pool, "not_a_real_expert", 1)

        self.assertIsNone(linked)
        self.assertEqual(error, "hubspot: unknown expert not_a_real_expert")

    def test_link_refuses_a_contact_not_in_the_copy(self):
        linked, error = link_expert(self.pool, self.keys[0], 999)

        self.assertIsNone(linked)
        self.assertEqual(error, "hubspot: contact 999 is not in the copy")

    def test_unlink_refuses_an_unknown_link(self):
        removed, error = unlink_expert(self.pool, self.keys[0])

        self.assertIsNone(removed)
        self.assertEqual(error, f"hubspot: {self.keys[0]} is not linked")

    def test_links_lists_every_prompt_key_with_its_state(self):
        linked_yes, linked_no, gone = self.keys[0], self.keys[1], self.keys[2]
        self.add_contact(1, active_retainer=True, name="Hidden Person",
                         email="hidden@example.test")
        self.add_contact(2, active_retainer=False)
        self.add_contact(3, active_retainer=True, gone=True)
        link_expert(self.pool, linked_yes, 1)
        link_expert(self.pool, linked_no, 2)
        link_expert(self.pool, gone, 3)

        states, error = list_links(self.pool)

        self.assertIsNone(error)
        self.assertEqual([state["expert"] for state in states], self.keys)
        by_expert = {state["expert"]: state for state in states}
        self.assertEqual(by_expert[linked_yes]["state"], "retainer yes")
        self.assertEqual(by_expert[linked_no]["state"], "retainer no")
        self.assertEqual(by_expert[gone]["state"], "contact gone")
        self.assertEqual(by_expert[self.keys[3]]["state"], "not linked")

        with self.assertLogs(level="INFO") as captured:
            run_links(self.pool)
        text = "\n".join(captured.output)
        self.assertIn(f"{linked_yes}: contact 1, retainer yes", text)
        self.assertIn(f"{linked_no}: contact 2, retainer no", text)
        self.assertIn(f"{gone}: contact 3, contact gone", text)
        self.assertIn(f"{self.keys[3]}: not linked", text)
        self.assertIn("hubspot: 3 linked, 1 retainers, "
                      f"{len(self.keys) - 3} not linked", text)
        self.assertNotIn("Hidden Person", text)
        self.assertNotIn("hidden@example.test", text)

    def test_a_link_whose_contact_row_is_missing_is_shown_as_contact_missing(self):
        expert = self.keys[0]
        self.add_contact(1, active_retainer=True)
        link_expert(self.pool, expert, 1)
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM hubspot_experts WHERE contact_id = %s", (1,))

        states, error = list_links(self.pool)

        self.assertIsNone(error)
        by_expert = {state["expert"]: state for state in states}
        self.assertEqual(by_expert[expert]["state"], "contact missing")

        with self.assertLogs(level="INFO") as captured:
            run_links(self.pool)
        text = "\n".join(captured.output)
        self.assertIn(f"{expert}: contact 1, contact missing", text)

    def test_grafana_reader_cannot_read_expert_contacts(self):
        link_expert(self.pool, self.keys[0], 1)
        created, error = ensure_reader(self.pool, TEST_ROLE, TEST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)

        with psycopg.connect(self.reader_url()) as conn:
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT * FROM expert_contacts").fetchall()
            conn.rollback()

    def test_schema_can_be_applied_twice_and_keeps_links(self):
        expert = self.keys[0]
        self.add_contact(1, active_retainer=True)
        link_expert(self.pool, expert, 1)

        first, error = apply_schema(self.pool)
        self.assertIsNone(error)
        second, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(first)
        self.assertTrue(second)

        self.assertEqual(self.link_row(expert)["contact_id"], 1)


if __name__ == "__main__":
    unittest.main()
