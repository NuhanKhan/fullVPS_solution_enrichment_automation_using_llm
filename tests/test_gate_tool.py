import csv
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import gate_tool
from enrichment.gate_store import check_run
from enrichment.retention import purge
from enrichment.run_lock import (
    RUN_LOCK_CLASS_ID,
    acquire_run_lock,
    acquire_run_locks,
    release_run_lock,
)
from tests.test_gate_store import (
    CHECK_TIME,
    MAIN_EXPERT,
    RULES,
    GateDatabaseTest,
    input_row,
    output_row,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_TOOL = REPO_ROOT / "gate_tool.py"
AT_TEXT = "2026-12-01T09:00:00Z"

HEADER = ["run", "row", "expert", "retainer", "email", "case_name", "fit", "confidence",
          "world", "reason", "warm_cold_new", "last_email", "notes"]


class ToolTest(GateDatabaseTest):

    def setUp(self):
        super().setUp()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        folder = Path(self.folder.name)
        (folder / "prompts").symlink_to(REPO_ROOT / "prompts", target_is_directory=True)
        self.output = folder / "output"

    def run_tool(self, *arguments: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "DATABASE_URL": TEST_DATABASE_URL,
            "GOOGLE_SERVICE_ACCOUNT_JSON": "test-service-account",
            "MISTRAL_API_KEY": "test-mistral",
            "OPENROUTER_API_KEY": "test-openrouter",
            "PYTHONPATH": str(REPO_ROOT),
        }
        return subprocess.run(
            [sys.executable, str(GATE_TOOL), *arguments],
            cwd=self.folder.name,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def report_path(self, run_id: int) -> Path:
        path = self.output / f"gate_run_{run_id}.csv"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def batch_report_path(self, first: int, last: int) -> Path:
        path = self.output / f"gate_runs_{first}-{last}.csv"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def read_report(self, run_id: int) -> list[list[str]]:
        with self.report_path(run_id).open(newline="", encoding="utf-8") as handle:
            return list(csv.reader(handle))

    def read_batch_report(self, first: int, last: int) -> list[list[str]]:
        with self.batch_report_path(first, last).open(newline="", encoding="utf-8") as handle:
            return list(csv.reader(handle))

    def add_contact(self, contact_id: int, active_retainer: bool = False, gone: bool = False) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO hubspot_experts (contact_id, active_retainer, gone_at) "
                "VALUES (%s, %s, %s)",
                (contact_id, active_retainer, datetime(2026, 1, 1, tzinfo=UTC) if gone else None),
            )

    def add_link(self, expert: str, contact_id: int) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, %s)",
                (expert, contact_id),
            )

    def make_run_old(self, run_id: int) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET created_at = now() - interval '91 days' WHERE id = %s",
                         (run_id,))

    def build_made_up_run(self) -> int:
        self.add_campaign(1, client_id=None)
        self.add_lead("ada@example.com", category="Interested")
        self.add_email("s1", "ada@example.com", sent_time=CHECK_TIME - timedelta(days=30),
                       subject="Earlier Matter")
        self.add_email("s2", "bob@example.com", sent_time=CHECK_TIME - timedelta(days=30),
                       is_bounced=True)

        run_id = self.add_run()
        self.add_job(run_id, 2, [
            output_row(2, email="ada@example.com", case_name="Alpha Case Name",
                       fit="strong_fit", confidence="90"),
            output_row(2, email="info@example.com", case_name="Beta Case Name",
                       fit="possible_fit", confidence="70"),
        ], input_row_value=input_row(2, filed="2026-05-01"))
        self.add_job(run_id, 3, [
            output_row(3, email="ada@example.com", case_name="Gamma Case Name",
                       fit="possible_fit", confidence="75"),
        ])
        self.add_job(run_id, 4, [
            output_row(4, email="dan@example.com", case_name="Delta Case Name",
                       fit="not_fit", confidence="10"),
        ])
        self.add_job(run_id, 5, [
            output_row(5, email="bob@example.com", case_name="Echo Case Name",
                       fit="strong_fit", confidence="60"),
        ])
        self.add_job(run_id, 6, [
            output_row(6, extract_error="llm: refused", case_name="Failed Case Name"),
        ])
        self.add_job(run_id, 7, [
            output_row(7, email="", case_name="Missing Email Case", confidence="50"),
        ])
        self.add_job(run_id, 8, [
            output_row(8, email="not an address", case_name="Bad Email Case",
                       confidence="40"),
        ])
        return run_id


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestTheCheckCommand(ToolTest):

    def test_the_csv_has_one_line_per_attorney_output_and_matches_cell_by_cell(self):
        run_id = self.build_made_up_run()

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read_report(run_id), [
            HEADER,
            [str(run_id), "2", MAIN_EXPERT, "unknown", "ada@example.com", "Alpha Case Name",
             "strong_fit", "90", "MAIN", "may be emailed", "warm", "2026-11-01",
             "campaign unknown"],
            [str(run_id), "2", MAIN_EXPERT, "unknown", "info@example.com", "Beta Case Name",
             "possible_fit", "70", "MAIN", "may be emailed", "new", "",
             "generic inbox; campaign unknown"],
            [str(run_id), "3", MAIN_EXPERT, "unknown", "ada@example.com", "Gamma Case Name",
             "possible_fit", "75", "MAIN", "better case in this list", "warm", "2026-11-01",
             "campaign unknown"],
            [str(run_id), "4", MAIN_EXPERT, "unknown", "dan@example.com", "Delta Case Name",
             "not_fit", "10", "MAIN", "no fit", "new", "", ""],
            [str(run_id), "5", MAIN_EXPERT, "unknown", "bob@example.com", "Echo Case Name",
             "strong_fit", "60", "MAIN", "bounced", "cold", "2026-11-01", ""],
            [str(run_id), "7", MAIN_EXPERT, "unknown", "", "Missing Email Case", "strong_fit",
             "50", "MAIN", "no email", "new", "", "no email"],
            [str(run_id), "8", MAIN_EXPERT, "unknown", "not an address", "Bad Email Case",
             "strong_fit", "40", "MAIN", "bad email", "new", "", "bad email"],
        ])

    def test_the_log_holds_counts_only(self):
        run_id = self.build_made_up_run()

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        text = completed.stdout + completed.stderr
        self.assertEqual(completed.returncode, 0, text)
        for count_line in ("may be emailed: 2", "better case in this list: 1", "no fit: 1",
                           "bounced: 1", "no email: 1", "bad email: 1"):
            self.assertIn(count_line, text)
        self.assertNotIn("ada@example.com", text)
        self.assertNotIn("info@example.com", text)
        self.assertNotIn("Alpha Case Name", text)
        self.assertNotIn(MAIN_EXPERT, text)

    def test_the_log_says_where_the_csv_is(self):
        run_id = self.build_made_up_run()

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertIn(f"output/gate_run_{run_id}.csv", completed.stderr)

    def test_a_cleared_run_writes_no_csv(self):
        run_id = self.build_made_up_run()
        self.make_run_old(run_id)
        counts, error = purge(self.pool, self.folder.name)
        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn(f"gate: run {run_id} was cleared after 90 days", completed.stderr)
        self.assertFalse(self.report_path(run_id).exists())

    def test_a_purge_waits_for_the_report_write_boundary(self):
        run_id = self.build_made_up_run()
        self.make_run_old(run_id)
        write_report = gate_tool.write_report

        def purge_during_write(report_run: int, rows: list[dict]):
            counts, error = purge(self.pool, self.folder.name)
            self.assertIsNone(error)
            self.assertEqual(counts["live_runs"], 1)
            self.assertEqual(counts["runs"], 0)
            return write_report(report_run, rows)

        pattern = str(self.output / "gate_run_{run_id}.csv")
        with (patch.object(gate_tool, "GATE_REPORT_PATTERN", pattern),
              patch.object(gate_tool, "write_report", side_effect=purge_during_write)):
            status = gate_tool.run_check(self.pool, run_id, AT_TEXT)

        self.assertEqual(status, 0)
        self.assertEqual(len(self.read_report(run_id)), 8)

    def test_a_running_run_writes_no_csv(self):
        run_id = self.build_made_up_run()
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET status = 'running' WHERE id = %s", (run_id,))

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {run_id} is not finished", completed.stderr)
        self.assertFalse(self.report_path(run_id).exists())

    def test_a_stopped_run_writes_no_csv(self):
        run_id = self.build_made_up_run()
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET status = 'stopped' WHERE id = %s", (run_id,))

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {run_id} is not finished", completed.stderr)
        self.assertFalse(self.report_path(run_id).exists())

    def test_a_run_that_does_not_exist_is_named(self):
        completed = self.run_tool("check", "--run", "987654", "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn("gate: run 987654 does not exist", completed.stderr)
        self.assertFalse(self.report_path(987654).exists())

    def test_an_empty_history_is_refused(self):
        run_id = self.add_run()

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn("gate: no mailing history copied", completed.stderr)
        self.assertFalse(self.report_path(run_id).exists())

    def test_a_stale_copy_warns(self):
        run_id = self.build_made_up_run()
        with self.pool.connection() as conn:
            conn.execute("UPDATE smartlead_campaigns SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=30),))
            conn.execute("UPDATE smartlead_leads SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=30),))
            conn.execute("UPDATE smartlead_emails SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=30),))

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("older than 24 hours", completed.stderr)

    def test_a_fresh_copy_does_not_warn(self):
        run_id = self.build_made_up_run()
        with self.pool.connection() as conn:
            conn.execute("UPDATE smartlead_campaigns SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=1),))
            conn.execute("UPDATE smartlead_leads SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=1),))
            conn.execute("UPDATE smartlead_emails SET copied_at = %s",
                         (CHECK_TIME - timedelta(hours=1),))

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("older than 24 hours", completed.stderr)

    def test_an_unreadable_at_is_refused(self):
        run_id = self.build_made_up_run()

        completed = self.run_tool("check", "--run", str(run_id), "--at", "yesterday afternoon")

        self.assertEqual(completed.returncode, 1)
        self.assertIn("gate: --at is not a time", completed.stderr)
        self.assertFalse(self.report_path(run_id).exists())

    def test_the_at_option_is_the_check_time(self):
        moment, error = gate_tool.check_time_from(AT_TEXT, self.pool)

        self.assertIsNone(error)
        self.assertEqual(moment, CHECK_TIME)

    def test_the_default_check_time_comes_from_the_database(self):
        moment, error = gate_tool.check_time_from(None, self.pool)

        self.assertIsNone(error)
        self.assertLess(abs((datetime.now(UTC) - moment).total_seconds()), 30)

    def test_the_default_check_time_is_used_when_at_is_missing(self):
        run_id = self.build_made_up_run()

        completed = self.run_tool("check", "--run", str(run_id))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(self.report_path(run_id).exists())


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestTheCommandWithACampaignMap(ToolTest):

    def test_the_older_case_reason_reaches_the_csv(self):
        self.add_campaign(7, client_id=None)
        self.add_lead("ada@example.com", campaign_id=7)
        self.add_email("s1", "ada@example.com", campaign_id=7,
                       sent_time=datetime(2026, 10, 1, tzinfo=UTC))
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, case_name="Older Case Name")],
                     input_row_value=input_row(2, filed="2026-01-01"))
        target = self.output / f"gate_run_{run_id}.csv"

        with patch("gate_tool.load_campaign_experts", return_value=({"7": MAIN_EXPERT}, None)), \
                patch("gate_tool.GATE_REPORT_PATTERN", str(target)):
            code = gate_tool.run_check(self.pool, run_id, AT_TEXT)

        self.assertEqual(code, 0)
        self.assertEqual(self.read_report(run_id), [
            HEADER,
            [str(run_id), "2", MAIN_EXPERT, "unknown", "ada@example.com", "Older Case Name",
             "strong_fit", "80", "MAIN", "older case", "cold", "2026-10-01", ""],
        ])

    def test_a_missing_campaign_map_only_adds_a_note(self):
        run_id = self.build_made_up_run()

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertIn("campaign unknown", report["rows"][0]["notes"])


class TestParseRunList(unittest.TestCase):

    def test_run_list_reads_ids_and_ranges(self):
        ids, error = gate_tool.parse_run_list("133,121,125,130-133,121")

        self.assertIsNone(error)
        self.assertEqual(ids, [121, 125, 130, 131, 132, 133])

    def test_run_list_errors(self):
        too_many = ",".join(str(number) for number in range(1, 202))
        for text in ("", "x", "9-3", "0", "0-3", "3-0", "-4", too_many):
            with self.subTest(text=text):
                ids, error = gate_tool.parse_run_list(text)
                self.assertIsNone(ids)
                self.assertTrue(error.startswith("gate:"), error)


class TestTheRunArguments(unittest.TestCase):

    def parse(self, arguments: list[str]) -> None:
        with patch.object(sys, "argv", ["gate_tool.py", "check", *arguments]):
            gate_tool.parse_args()

    def test_run_and_runs_cannot_be_given_together(self):
        with self.assertRaises(SystemExit) as raised:
            self.parse(["--run", "1", "--runs", "1-2"])

        self.assertEqual(raised.exception.code, 2)

    def test_one_of_them_is_required(self):
        with self.assertRaises(SystemExit) as raised:
            self.parse([])

        self.assertEqual(raised.exception.code, 2)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestTheBatchCheck(ToolTest):

    def add_candidate_run(self, expert: str, row_index: int, email: str, fit: str,
                          confidence: str) -> int:
        run_id = self.add_run(expert=expert)
        self.add_job(run_id, row_index, [
            output_row(row_index, expert=expert, email=email, case_name="Example Case Name",
                       fit=fit, confidence=confidence),
        ])
        return run_id

    def test_a_batch_gives_one_email_per_address_over_all_runs(self):
        self.add_history()
        first = self.add_candidate_run("expert_a", 2, "ada@example.com", "strong_fit", "99")
        second = self.add_candidate_run("expert_b", 2, "ada@example.com", "possible_fit", "10")
        self.add_contact(1, active_retainer=True)
        self.add_link("expert_b", 1)

        completed = self.run_tool("check", "--runs", f"{first}-{second}", "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        rows = self.read_batch_report(first, second)
        by_expert = {row[2]: row for row in rows[1:]}
        self.assertEqual(by_expert["expert_a"][9], "better case in this list")
        self.assertEqual(by_expert["expert_a"][3], "unknown")
        self.assertEqual(by_expert["expert_b"][9], "may be emailed")
        self.assertEqual(by_expert["expert_b"][3], "yes")

    def test_a_batch_with_an_unfinished_run_writes_nothing_and_names_it(self):
        first = self.add_candidate_run("expert_a", 2, "ada@example.com", "strong_fit", "99")
        second = self.add_run(status="running")

        completed = self.run_tool("check", "--runs", f"{first}-{second}", "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {second} is not finished", completed.stderr)
        self.assertFalse(self.batch_report_path(first, second).exists())

    def test_a_batch_with_a_cleared_or_missing_run_writes_nothing(self):
        first = self.add_candidate_run("expert_a", 2, "ada@example.com", "strong_fit", "99")
        missing = first + 1000
        completed = self.run_tool("check", "--runs", f"{first},{missing}", "--at", AT_TEXT)
        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {missing} does not exist", completed.stderr)

        self.make_run_old(first)
        counts, error = purge(self.pool, self.folder.name)
        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)
        cleared = first
        completed = self.run_tool("check", "--runs", f"{first},{missing}", "--at", AT_TEXT)
        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {cleared} was cleared after 90 days", completed.stderr)
        self.assertFalse(self.batch_report_path(first, missing).exists())
        self.assertFalse(self.report_path(first).exists())

    def test_a_batch_report_is_named_by_its_lowest_and_highest_run(self):
        self.add_history()
        first = self.add_candidate_run("expert_a", 2, "ada@example.com", "strong_fit", "90")
        second = self.add_candidate_run("expert_b", 3, "bob@example.com", "strong_fit", "80")

        completed = self.run_tool("check", "--runs", f"{second},{first}", "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(self.batch_report_path(first, second).exists())
        self.assertIn(f"gate_runs_{first}-{second}.csv", completed.stderr)

    def test_a_batch_refuses_when_one_run_is_locked_and_leaves_no_lock_behind(self):
        first = self.add_candidate_run("expert_a", 2, "ada@example.com", "strong_fit", "90")
        second = self.add_candidate_run("expert_b", 3, "bob@example.com", "strong_fit", "80")
        held, error = acquire_run_lock(TEST_DATABASE_URL, second)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, held)

        completed = self.run_tool("check", "--runs", f"{first}-{second}", "--at", AT_TEXT)

        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"gate: run {second} is being worked on by another process",
                      completed.stderr)
        self.assertFalse(self.batch_report_path(first, second).exists())

        free, error = acquire_run_lock(TEST_DATABASE_URL, first)
        self.assertIsNone(error)
        self.assertIsNotNone(free)
        release_run_lock(free)

    def test_acquire_run_locks_uses_one_connection(self):
        first = self.add_run()
        second = self.add_run()

        connection, error = acquire_run_locks(TEST_DATABASE_URL, [first, second])

        self.assertIsNone(error)
        self.addCleanup(release_run_lock, connection)
        backend = connection.execute("SELECT pg_backend_pid()").fetchone()[0]
        with self.pool.connection() as conn:
            locked = conn.execute(
                "SELECT objid::bigint FROM pg_locks WHERE locktype = 'advisory' "
                "AND classid = %s AND objsubid = 2 AND pid = %s AND granted",
                (RUN_LOCK_CLASS_ID, backend),
            ).fetchall()
        self.assertEqual(sorted(row[0] for row in locked), [first, second])

    def test_release_drops_every_lock(self):
        first = self.add_run()
        second = self.add_run()
        connection, error = acquire_run_locks(TEST_DATABASE_URL, [first, second])
        self.assertIsNone(error)

        release_run_lock(connection)

        for run_id in (first, second):
            with self.subTest(run_id=run_id):
                again, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
                self.assertIsNone(error)
                self.assertIsNotNone(again)
                release_run_lock(again)

    def test_the_retainer_counts_are_logged_and_the_log_holds_no_address(self):
        self.add_history()
        run_id = self.add_run(expert=MAIN_EXPERT)
        self.add_job(run_id, 2, [
            output_row(2, expert="expert_a", email="ada@example.com", fit="strong_fit"),
        ])
        self.add_job(run_id, 3, [
            output_row(3, expert="expert_b", email="bob@example.com", fit="strong_fit"),
        ])
        self.add_job(run_id, 4, [
            output_row(4, expert="expert_b", email="cyn@example.com", fit="not_fit"),
        ])
        self.add_contact(1, active_retainer=True)
        self.add_link("expert_b", 1)

        completed = self.run_tool("check", "--run", str(run_id), "--at", AT_TEXT)

        text = completed.stdout + completed.stderr
        self.assertEqual(completed.returncode, 0, text)
        self.assertIn("gate: retainer yes: 1, no: 0, unknown: 1", text)
        self.assertNotIn("ada@example.com", text)
        self.assertNotIn("bob@example.com", text)


if __name__ == "__main__":
    unittest.main()
