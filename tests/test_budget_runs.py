import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.board_runner import resume_board_run, run_board
from enrichment.budget import MonthBudget, save_limits
from enrichment.config import MATCH_RUN_EXPERT
from enrichment.db import apply_schema
from enrichment.job_queue import (
    add_jobs,
    claim_job,
    create_run,
    finish_job,
    finish_run,
)
from enrichment.match_check_run import run_check_unjudged, run_checks
from enrichment.match_pipeline import resume_match_run, run_match_pipeline
from enrichment.match_run import run_ai_eval, run_cases
from enrichment.pipeline import resume_run, run_pipeline
from enrichment.reader_run import run_read, run_reads
from enrichment.steps import now_utc
from enrichment.store import save_extract
from main import retry_failed_run
from match_tool import parse_args
from tests.budget_helpers import TEST_DB_POOL_SIZE, add_reservation, add_tool_cost
from tests.test_board_runner import (
    BOARD_SHEET,
    BOARD_TAB,
    EXPERT,
    HEADERS,
    LABEL,
    PROMPTS,
    FakeOpenRouter,
    FakeService,
    complaint_rows,
    native_text,
)
from tests.test_pipeline import FakeOpenRouter as PipelineOpenRouter

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, readings, matches, tool_costs, "
    "job_steps, jobs, runs, ocr_texts, extracts CASCADE"
)

LINK_COLUMN = "Complaint Link"

STATUS_COLUMN = 2
PROGRESS_COLUMN = 4
OUTPUT_COLUMN = 5


def sheet_link(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def match_setup() -> dict:
    """The parts of a match setup the plan reads, without loading every prompt from disk."""

    return {
        "profiles": {EXPERT: {"specialty": "a specialty", "accepts": ["a claim"], "rejects": []}},
        "question": {
            "instructions": "Field: {{specialty}}\nAccepts: {{accepts}}\nRejects: {{rejects}}",
            "levels": ["0", "1", "2"],
        },
        "reader": {"template": "read it", "version": "reader-1"},
        "prompts_by_expert": {EXPERT: PROMPTS},
        "jev_version": "jev-1",
    }


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class BudgetRunTestCase(unittest.TestCase):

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
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

        patchers = [
            patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.get_pdf_text", side_effect=native_text),
            patch("enrichment.pipeline.get_service_account_email",
                  return_value=("service@example.com", None)),
            patch("enrichment.board_runner.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.board_runner.read_expert_map", return_value=({LABEL: EXPERT}, None)),
            patch("enrichment.board_runner.prompt_keys", return_value=({EXPERT}, None)),
            patch("enrichment.match_check_run.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.match_pipeline.load_match_setup", return_value=(match_setup(), None)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_limits(self, alert: float, stop: float) -> None:
        saved, error = save_limits(self.pool, alert, stop)
        self.assertIsNone(error)
        self.assertTrue(saved)

    def count(self, table: str) -> int:
        with self.pool.connection() as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def run_status(self, run_id: int) -> str:
        with self.pool.connection() as conn:
            return conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,)).fetchone()[0]

    def job_statuses(self, run_id: int) -> list[str]:
        with self.pool.connection() as conn:
            return [row[0] for row in conn.execute(
                "SELECT status FROM jobs WHERE run_id = %s ORDER BY row_index", (run_id,)
            ).fetchall()]

    def job_counts(self, run_id: int) -> dict:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT status, count(*) FROM jobs WHERE run_id = %s GROUP BY status", (run_id,)
            ).fetchall()
        return dict(rows)

    def hold_is_unresolved(self) -> bool:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT unresolved FROM spending_reservations ORDER BY id LIMIT 1"
            ).fetchone()[0]

    def add_expired_hold(self) -> None:
        add_reservation(self.pool, 0.9, expired=True)

    def job_errors(self, run_id: int) -> list[str | None]:
        with self.pool.connection() as conn:
            return [row[0] for row in conn.execute(
                "SELECT error FROM jobs WHERE run_id = %s ORDER BY row_index", (run_id,)
            ).fetchall()]

    def seed_cached(self, url: str, prompt_version: str = "v1", fit: str | None = "not_fit") -> None:
        entry = {
            "url": url,
            "expert": EXPERT,
            "prompt_version": prompt_version,
            "source": "native",
            "cost": 0.0,
            "email_lookup": True,
            "extract": {"attorneys": [], "expert_fit": fit},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)

    def make_run(self, rows: int = 2, expert: str = EXPERT, status: str = "stopped",
                 settings: dict | None = None) -> int:
        stored = settings if settings is not None else {"lookup_enabled": False, "prompt_change": "stop"}
        run_id, error = create_run(self.pool, "file-0", "Final", "Output", expert, stored)
        self.assertIsNone(error)
        rows_to_add = []
        for offset in range(rows):
            rows_to_add.append({
                "row_index": 2 + offset,
                LINK_COLUMN: f"https://example.com/file-0/{offset}.pdf",
            })
        added, error = add_jobs(self.pool, run_id, rows_to_add)
        self.assertIsNone(error)
        self.assertEqual(added, rows)
        if status != "running":
            finish_run(self.pool, run_id, status)
        return run_id

    def finish_a_row(self, run_id: int, failed: bool = False, cost: float = 0.01) -> None:
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        output_rows = [{"row_index": job["row_index"], "expert": EXPERT, "expert_fit": "not_fit"}]
        finished, error = finish_job(
            self.pool, job["id"], output_rows, cost, "extract: boom" if failed else None,
        )
        self.assertIsNone(error)
        self.assertTrue(finished)

    def expert_sheet(self, sheet_id: str = "file-0", rows: int = 5) -> FakeService:
        return FakeService({sheet_id: {"Final": complaint_rows(rows, sheet_id)}})

    def board_service(self, file_links: list[str]) -> FakeService:
        rows = [list(HEADERS)]
        for row_number, link in enumerate(file_links, start=1):
            rows.append([LABEL, "Open file", "NOT STARTED", "2026-11-20"])
        links = {}
        for row_number, link in enumerate(file_links, start=1):
            links[(BOARD_SHEET, BOARD_TAB, row_number, 1)] = link
        return FakeService({BOARD_SHEET: {BOARD_TAB: rows}}, links)

    def board_cell(self, service: FakeService, row_number: int, column: int) -> str:
        rows = service.sheets[BOARD_SHEET][BOARD_TAB]
        if row_number - 1 >= len(rows):
            return ""
        row = rows[row_number - 1]
        if column >= len(row):
            return ""
        return row[column]

    def run_expert_run(self, service: FakeService, dry_run: bool = False,
                       openrouter: FakeOpenRouter | None = None, workers: int = 1,
                       lookup_enabled: bool = False):
        return run_pipeline(
            self.pool, service, None, openrouter or FakeOpenRouter(), sheet_link("file-0"), EXPERT,
            None, None, 2, None, lookup_enabled, "stop", dry_run, None, workers,
        )

    def run_the_board(self, service: FakeService, files: list[FakeService], dry_run: bool = False,
                      max_cost: float | None = None):
        return run_board(
            self.pool, service, files, None, FakeOpenRouter(), sheet_link(BOARD_SHEET),
            self.tmp_dir.name, workers=1, max_cost=max_cost, dry_run=dry_run,
            lookup_enabled=False, prompt_change="stop",
        )


class TestExpertRunMonthStop(BudgetRunTestCase):

    def test_a_new_run_at_the_stop_amount_starts_nothing(self):
        self.set_limits(0.0, 0.0)
        service = self.expert_sheet()

        summary, error = self.run_expert_run(service)

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertIn("stop amount", error)
        self.assertEqual(self.count("runs"), 0)
        self.assertEqual(self.count("jobs"), 0)
        self.assertEqual(service.writes, [])

    def test_a_fully_cached_run_at_the_stop_amount_still_runs(self):
        self.set_limits(0.0, 0.0)
        service = self.expert_sheet(rows=1)
        self.seed_cached("https://example.com/file-0/0.pdf")
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert_run(service, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(self.run_status(summary["run_id"]), "finished")
        self.assertEqual(openrouter.calls, 0)

    def test_a_cached_row_that_disappears_after_planning_is_refused(self):
        self.set_limits(0.0, 0.0)
        service = self.expert_sheet(rows=1)
        self.seed_cached("https://example.com/file-0/0.pdf")
        openrouter = FakeOpenRouter()

        with patch("enrichment.pipeline.load_extract", return_value=(None, None)):
            summary, error = self.run_expert_run(service, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped_by"], "month")
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.run_status(summary["run_id"]), "stopped")
        self.assertEqual(self.job_statuses(summary["run_id"]), ["queued"])

    def test_a_dry_run_at_the_stop_amount_is_not_refused(self):
        self.set_limits(100.0, 200.0)
        add_tool_cost(self.pool, 250.0, self.month_start())
        service = self.expert_sheet(rows=3)

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_expert_run(service, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["new"], 3)
        self.assertEqual(service.writes, [])
        self.assertEqual(self.count("runs"), 0)
        self.assertIn("stop amount", "\n".join(captured.output))

    def month_start(self):
        from tests.budget_helpers import month_start

        return month_start(self.pool)

    def test_an_expert_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()
        service = self.expert_sheet(rows=1)

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.run_expert_run(service, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_a_dry_run_under_the_stop_amount_logs_the_month(self):
        service = self.expert_sheet(rows=1)

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_expert_run(service, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertIn("this month: $0.00 of $2000.00 spent", "\n".join(captured.output))

    def test_the_run_stops_when_the_month_reaches_the_stop_amount(self):
        self.set_limits(0.0, 0.02)
        service = self.expert_sheet(rows=5)

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.run_expert_run(service)

        self.assertIsNone(error)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(summary["stopped_by"], "month")
        self.assertEqual(summary["jobs_left"], 3)
        self.assertEqual(self.run_status(summary["run_id"]), "stopped")
        self.assertEqual(self.job_counts(summary["run_id"]), {"done": 2, "queued": 3})
        output = "\n".join(captured.output)
        self.assertIn(
            f"monthly stop amount of $0.02 reached, continue with --resume {summary['run_id']} "
            "after the limit is raised or in a new month",
            output,
        )

    def test_a_scan_paid_before_the_extract_is_resumed_without_paying_ocr_again(self):
        self.set_limits(0.0, 0.055)
        service = self.expert_sheet(rows=1)
        calls = {"ocr": 0}

        def scan_text(client, url, steps=None, no_ocr=False, month=None):
            calls["ocr"] += 1
            steps.record("ocr", "ok", now_utc(), 1, 0.054, "scan")
            return {"text": "scanned complaint", "source": "ocr", "error": None, "cost": 0.054,
                    "reservation": None}

        openrouter = FakeOpenRouter()
        with patch("enrichment.pipeline.get_pdf_text", side_effect=scan_text):
            summary, error = self.run_expert_run(service, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped_by"], "month")
        self.assertEqual(summary["jobs_left"], 1)
        self.assertAlmostEqual(summary["cost_usd"], 0.054)
        run_id = summary["run_id"]
        self.assertEqual(self.job_statuses(run_id), ["queued"])

        self.set_limits(0.0, 2000.0)
        _resumed, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(calls["ocr"], 1)
        with self.pool.connection() as conn:
            steps = conn.execute(
                "SELECT step, status, cost FROM job_steps WHERE run_id = %s ORDER BY id", (run_id,)
            ).fetchall()
        ocr_costs = [float(step[2]) for step in steps if step[0] == "ocr" and step[1] == "ok"]
        extract_costs = [float(step[2]) for step in steps if step[0] == "extract" and step[1] == "ok"]
        self.assertEqual(ocr_costs, [0.054])
        self.assertEqual(extract_costs, [0.01])
        self.assertAlmostEqual(sum(float(step[2]) for step in steps), 0.064)
        with self.pool.connection() as conn:
            job_cost = float(conn.execute(
                "SELECT cost FROM jobs WHERE run_id = %s", (run_id,)
            ).fetchone()[0])
        self.assertAlmostEqual(job_cost, 0.064)

    def test_an_extract_paid_before_a_lookup_is_resumed_without_paying_the_extract_again(self):
        self.set_limits(0.0, 0.012)
        service = self.expert_sheet(rows=1)
        reply = {
            "attorneys": [
                {"first_name": "Ann", "last_name": "Lee", "email": None, "phone": "", "address": ""},
            ],
            "case_name_short": "A v B",
            "summary": "A short summary.",
            "expert_fit": "possible_fit",
            "outreach_one_liner": "An opening line.",
        }
        openrouter = PipelineOpenRouter(extract_reply=reply, lookup_reply={"emails": []})

        summary, error = self.run_expert_run(service, openrouter=openrouter, lookup_enabled=True)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped_by"], "month")
        self.assertEqual(summary["jobs_left"], 1)
        run_id = summary["run_id"]
        self.assertEqual(self.job_statuses(run_id), ["queued"])

        self.set_limits(0.0, 2000.0)
        _resumed, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(self.run_status(run_id), "finished")
        requests = openrouter.chat.completions.requests
        extract_requests = [request for request in requests if "response_format" in request]
        lookup_requests = [request for request in requests if "response_format" not in request]
        self.assertEqual(len(extract_requests), 1)
        self.assertEqual(len(lookup_requests), 1)
        with self.pool.connection() as conn:
            steps = conn.execute(
                "SELECT step, status, cost FROM job_steps WHERE run_id = %s ORDER BY id", (run_id,)
            ).fetchall()
        extract_costs = [float(step[2]) for step in steps if step[0] == "extract" and step[1] == "ok"]
        lookup_costs = [float(step[2]) for step in steps
                        if step[0] == "email_lookup" and step[1] == "ok"]
        self.assertEqual(extract_costs, [0.01])
        self.assertEqual(lookup_costs, [0.01])

    def test_two_workers_make_only_one_paid_call_at_the_last_dollars(self):
        self.set_limits(0.0, 0.015)
        service = self.expert_sheet(rows=4)
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert_run(service, openrouter=openrouter, workers=2)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(summary["stopped_by"], "month")

    def test_resume_after_the_limit_is_raised_finishes_the_run(self):
        self.set_limits(0.0, 0.02)
        service = self.expert_sheet(rows=5)
        stopped_summary, error = self.run_expert_run(service)
        self.assertIsNone(error)
        self.assertEqual(stopped_summary["stopped_by"], "month")

        self.set_limits(0.0, 2000.0)
        summary, error = resume_run(
            self.pool, None, FakeOpenRouter(), stopped_summary["run_id"], None, 1, None,
        )

        self.assertIsNone(error)
        self.assertFalse(summary["stopped_early"])
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(self.run_status(stopped_summary["run_id"]), "finished")
        self.assertEqual(self.job_statuses(stopped_summary["run_id"]), ["done"] * 5)

    def test_with_no_limit_reached_the_run_behaves_as_before(self):
        service = self.expert_sheet(rows=3)

        summary, error = self.run_expert_run(service)

        self.assertIsNone(error)
        self.assertFalse(summary["stopped_early"])
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(summary["processed"], 3)
        self.assertEqual(self.run_status(summary["run_id"]), "finished")

    def test_a_failed_month_write_stops_the_run_and_is_named(self):
        run_id = self.make_run(rows=3, status="running")

        def broken_reserve(self, amount, note=""):
            message = "db: reserve: boom"
            self.mark_stopped("database", message)
            return (None, message)

        with patch.object(MonthBudget, "reserve", broken_reserve), \
                self.assertLogs(level="ERROR") as captured:
            from enrichment.runner import run_workers

            summary, error = run_workers(
                self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 1,
                lookup_enabled=False, redo_changed=False, max_cost=None,
            )

        self.assertIsNone(error)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(summary["stopped_by"], "database")
        self.assertEqual(self.job_counts(run_id), {"done": 1, "queued": 2})
        self.assertEqual(self.run_status(run_id), "stopped")
        self.assertTrue(self.job_errors(run_id)[0].startswith("db: "))
        self.assertIn("could not be settled", "\n".join(captured.output))

    def test_the_max_cost_stop_is_still_named(self):
        service = self.expert_sheet(rows=3)

        summary, error = run_pipeline(
            self.pool, service, None, FakeOpenRouter(), sheet_link("file-0"), EXPERT,
            None, None, 2, None, False, "stop", False, 0.01, 1,
        )

        self.assertIsNone(error)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(summary["stopped_by"], "max_cost")
        self.assertEqual(summary["processed"], 1)


class TestResumeRunMonthStop(BudgetRunTestCase):

    def test_a_paid_resume_at_the_stop_amount_puts_nothing_back(self):
        run_id = self.make_run(rows=3, status="stopped")
        self.finish_a_row(run_id)
        working, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual(working["row_index"], 3)
        self.set_limits(0.0, 0.0)
        openrouter = FakeOpenRouter()

        summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.job_statuses(run_id), ["done", "working", "queued"])
        self.assertEqual(self.run_status(run_id), "stopped")

    def test_a_fully_cached_resume_at_the_stop_amount_finishes(self):
        run_id = self.make_run(rows=2, status="stopped")
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")
        self.set_limits(0.0, 0.0)
        openrouter = FakeOpenRouter()

        summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(openrouter.calls, 0)


class TestRetryMonthStop(BudgetRunTestCase):

    def finished_run_with_a_failure(self) -> int:
        run_id = self.make_run(rows=2, status="running")
        self.finish_a_row(run_id, failed=True)
        self.finish_a_row(run_id)
        finish_run(self.pool, run_id, "finished")
        return run_id

    def test_a_retry_at_the_stop_amount_puts_nothing_back(self):
        run_id = self.finished_run_with_a_failure()
        self.set_limits(0.0, 0.0)
        openrouter = FakeOpenRouter()

        summary, error = retry_failed_run(
            FakeService(), self.pool, None, openrouter, run_id, 1, None, False,
            self.tmp_dir.name,
        )

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.job_statuses(run_id), ["done", "done"])
        self.assertEqual(self.run_status(run_id), "finished")

    def test_a_retry_with_nothing_failed_is_not_refused(self):
        run_id = self.make_run(rows=2, status="running")
        self.finish_a_row(run_id)
        self.finish_a_row(run_id)
        finish_run(self.pool, run_id, "finished")
        self.set_limits(0.0, 0.0)

        summary, error = retry_failed_run(
            FakeService(), self.pool, None, FakeOpenRouter(), run_id, 1, None, False,
            self.tmp_dir.name,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["retryable"], 0)


class TestBoardMonthStop(BudgetRunTestCase):

    def test_a_board_at_the_stop_amount_starts_no_file(self):
        self.set_limits(0.0, 0.0)
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet()]

        summary, error = self.run_the_board(service, files)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(self.count("runs"), 0)
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "NOT STARTED")

    def test_a_fully_cached_board_file_at_the_stop_amount_runs(self):
        self.set_limits(0.0, 0.0)
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet(rows=2)]
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")

        summary, error = self.run_the_board(service, files)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")

    def test_a_board_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet()]

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.run_the_board(service, files, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_a_board_dry_run_at_the_stop_amount_is_not_refused(self):
        self.set_limits(100.0, 200.0)
        add_tool_cost(self.pool, 250.0, self.month_start())
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet()]

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_the_board(service, files, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(service.writes, [])
        self.assertEqual(self.count("runs"), 0)
        self.assertIn("stop amount", "\n".join(captured.output))

    def month_start(self):
        from tests.budget_helpers import month_start

        return month_start(self.pool)

    def test_the_month_is_checked_before_a_file_starts(self):
        service = self.board_service([sheet_link("file-0"), sheet_link("file-1")])
        files = [self.expert_sheet(rows=1)]
        passed = {"spent": 0.0, "held": 0.0, "alert": 1600.0, "stop": 2000.0}
        calls = {"count": 0}

        def check(pool, expire_holds=True):
            calls["count"] += 1
            if calls["count"] == 1:
                return (passed, None)
            return (None, ("budget: this month's stop amount of $1.00 is reached "
                           "($1.00 spent or held), nothing was started"))

        with patch("enrichment.board_runner.check_month", side_effect=check):
            summary, error = self.run_the_board(service, files)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(summary["left_not_started"], 1)
        self.assertEqual(self.count("runs"), 0)
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.board_cell(service, 3, STATUS_COLUMN), "NOT STARTED")

    def test_later_files_stay_not_started_and_the_stopped_file_says_so(self):
        self.set_limits(0.0, 0.02)
        service = self.board_service([sheet_link("file-0"), sheet_link("file-1")])
        files = [self.expert_sheet(rows=5)]

        summary, error = self.run_the_board(service, files)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(summary["left_not_started"], 1)
        self.assertEqual(summary["stopped_by"], "month")
        progress = self.board_cell(service, 2, PROGRESS_COLUMN)
        self.assertTrue(progress.startswith("stopped at monthly limit"), progress)
        self.assertEqual(self.board_cell(service, 3, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.board_cell(service, 3, PROGRESS_COLUMN), "")

    def test_a_board_slot_cannot_take_a_held_reservation(self):
        self.set_limits(0.0, 1.0)
        holder_pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=1, open=False)
        holder_pool.open()
        holder_pool.wait()
        self.addCleanup(holder_pool.close)
        holder = MonthBudget(holder_pool)
        reservation, error = holder.reserve(0.995, "other command")
        self.assertIsNone(error)
        self.assertIsNotNone(reservation)
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet(rows=2)]
        openrouter = FakeOpenRouter()

        summary, error = run_board(
            self.pool, service, files, None, openrouter, sheet_link(BOARD_SHEET),
            self.tmp_dir.name, workers=1, max_cost=None, dry_run=False,
            lookup_enabled=False, prompt_change="stop",
        )

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "IN PROGRESS")
        self.assertTrue(self.board_cell(service, 2, PROGRESS_COLUMN).startswith(
            "stopped at monthly limit"))

    def test_a_finished_board_resume_at_the_stop_amount_still_exports(self):
        settings = {
            "lookup_enabled": False,
            "prompt_change": "stop",
            "board": {"sheet_id": BOARD_SHEET, "tab": BOARD_TAB, "row_index": 2,
                      "expert_label": LABEL},
        }
        run_id = self.make_run(rows=2, status="running", settings=settings)
        self.finish_a_row(run_id)
        self.finish_a_row(run_id)
        finish_run(self.pool, run_id, "finished")
        self.set_limits(0.0, 0.0)
        service = self.board_service([sheet_link("file-0")])
        service.sheets["file-0"] = {"Final": complaint_rows(2, "file-0")}
        service.add_gid("file-0", "Final")

        summary, error = resume_board_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None,
            self.tmp_dir.name,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")


class TestResumeBoardMonthStop(BudgetRunTestCase):

    def stopped_board_file(self) -> tuple[FakeService, FakeService, int]:
        service = self.board_service([sheet_link("file-0")])
        files = [self.expert_sheet(rows=2)]
        summary, error = self.run_the_board(service, files, max_cost=0.01)
        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        with self.pool.connection() as conn:
            run_id = conn.execute("SELECT id FROM runs").fetchone()[0]
        sheets = {}
        for source in (service, files[0]):
            for sheet_id, tabs in source.sheets.items():
                target = sheets.setdefault(sheet_id, {})
                for title, rows in tabs.items():
                    target[title] = [list(row) for row in rows]
        merged = FakeService(sheets, dict(service.links))
        return service, merged, run_id

    def test_a_paid_board_resume_at_the_stop_amount_puts_nothing_back(self):
        _, service, run_id = self.stopped_board_file()
        self.set_limits(0.0, 0.0)

        summary, error = resume_board_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None,
            self.tmp_dir.name,
        )

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(self.job_counts(run_id), {"done": 1, "queued": 1})
        self.assertEqual(self.run_status(run_id), "stopped")

    def test_a_fully_cached_board_resume_at_the_stop_amount_finishes(self):
        _, service, run_id = self.stopped_board_file()
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")
        self.set_limits(0.0, 0.0)

        summary, error = resume_board_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None,
            self.tmp_dir.name,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.run_status(run_id), "finished")

    def test_a_board_resume_after_the_limit_is_raised_finishes(self):
        _, service, run_id = self.stopped_board_file()
        self.set_limits(0.0, 2000.0)

        summary, error = resume_board_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None,
            self.tmp_dir.name,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.run_status(run_id), "finished")


class TestMatchPipelineMonthStop(BudgetRunTestCase):

    def test_a_match_run_at_the_stop_amount_starts_nothing(self):
        self.set_limits(0.0, 0.0)
        service = self.expert_sheet()

        summary, error = run_match_pipeline(
            self.pool, service, None, FakeOpenRouter(), sheet_link("file-0"), None, None,
            2, None, False, "stop", False, None, 1,
        )

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(service.writes, [])
        self.assertEqual(self.count("runs"), 0)

    def test_a_match_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()
        service = self.expert_sheet(rows=1)

        with self.assertLogs(level="WARNING") as captured:
            summary, error = run_match_pipeline(
                self.pool, service, None, FakeOpenRouter(), sheet_link("file-0"), None, None,
                2, None, False, "stop", True, None, 1,
            )

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_a_match_dry_run_at_the_stop_amount_is_not_refused(self):
        self.set_limits(0.0, 0.0)
        service = self.expert_sheet(rows=2)

        with self.assertLogs(level="INFO") as captured:
            summary, error = run_match_pipeline(
                self.pool, service, None, FakeOpenRouter(), sheet_link("file-0"), None, None,
                2, None, False, "stop", True, None, 1,
            )

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(service.writes, [])
        self.assertEqual(self.count("runs"), 0)
        self.assertIn("stop amount", "\n".join(captured.output))

    def test_a_match_resume_at_the_stop_amount_puts_nothing_back(self):
        run_id = self.make_run(rows=2, expert=MATCH_RUN_EXPERT, status="stopped")
        working, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual(working["row_index"], 2)
        self.set_limits(0.0, 0.0)
        openrouter = FakeOpenRouter()

        summary, error = resume_match_run(
            self.pool, None, openrouter, run_id, None, 1, None,
        )

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.job_statuses(run_id), ["working", "queued"])
        self.assertEqual(self.run_status(run_id), "stopped")


class AskEngine:
    """A paid loop's engine with a fixed cost per case and no network."""

    name = "fake"
    version = "v1"
    estimated_cost = 0.01

    def __init__(self):
        self.asked = 0

    def ask(self, case):
        self.asked += 1
        return ([], 0.01, {}, None)

    def predictions(self, entry, named=()):
        return []

    def unknown(self, entry):
        return []


class TestPaidLoopsMonthStop(BudgetRunTestCase):

    def test_ai_eval_at_the_stop_amount_asks_nothing(self):
        self.set_limits(0.0, 0.0)
        engine = AskEngine()

        result, error = run_ai_eval(
            self.pool, engine, {}, [{"url": "https://example.com/a.pdf"}],
            workers=1, max_cost=None,
        )

        self.assertIsNone(result)
        self.assertTrue(error.startswith("budget: "))
        self.assertEqual(engine.asked, 0)

    def test_an_ai_eval_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()

        with self.assertLogs(level="WARNING") as captured:
            result, error = run_ai_eval(
                self.pool, AskEngine(), {}, [{"url": "https://example.com/a.pdf"}],
                workers=1, max_cost=None, dry_run=True,
            )

        self.assertIsNone(error)
        self.assertTrue(result["dry_run"])
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_ai_eval_dry_run_logs_the_month(self):
        engine = AskEngine()

        with self.assertLogs(level="INFO") as captured:
            result, error = run_ai_eval(
                self.pool, engine, {}, [{"url": "https://example.com/a.pdf"}],
                workers=1, max_cost=None, dry_run=True,
            )

        self.assertIsNone(error)
        self.assertTrue(result["dry_run"])
        self.assertIn("this month: $0.00 of $2000.00 spent", "\n".join(captured.output))

    def test_ai_eval_dry_run_at_the_stop_amount_is_not_refused(self):
        self.set_limits(0.0, 0.0)
        engine = AskEngine()

        with self.assertLogs(level="WARNING") as captured:
            result, error = run_ai_eval(
                self.pool, engine, {}, [{"url": "https://example.com/a.pdf"}],
                workers=1, max_cost=None, dry_run=True,
            )

        self.assertIsNone(error)
        self.assertTrue(result["dry_run"])
        self.assertIn("stop amount", "\n".join(captured.output))

    def test_the_match_loop_stops_at_the_month_amount(self):
        self.set_limits(0.0, 0.02)
        engine = AskEngine()
        sample = [{"url": f"https://example.com/{index}.pdf"} for index in range(5)]

        stats, error = run_cases(self.pool, engine, sample, workers=1, max_cost=None)

        self.assertIsNone(error)
        self.assertTrue(stats["stopped_early"])
        self.assertEqual(stats["stopped_by"], "month")
        self.assertEqual(engine.asked, 1)

    def test_the_reader_loop_stops_at_the_month_amount(self):
        self.set_limits(0.0, 0.02)
        cases = [{"url": f"https://example.com/{index}.pdf"} for index in range(5)]
        asked = {"count": 0}

        def read_case(client, template, text):
            asked["count"] += 1
            return ({"summary": "a summary"}, 0.01, {}, None)

        with patch("enrichment.reader_run.get_text",
                   return_value={"text": "text", "source": "native", "error": None, "cost": 0.0,
                                 "reservation": None}), \
                patch("enrichment.reader_run.read_case", side_effect=read_case):
            stats, error = run_reads(self.pool, None, FakeOpenRouter(), "prompt", "v1", cases, 1, None)

        self.assertIsNone(error)
        self.assertTrue(stats["stopped_early"])
        self.assertEqual(stats["stopped_by"], "month")
        self.assertEqual(asked["count"], 2)

    def test_the_check_loop_stops_at_the_month_amount(self):
        self.set_limits(0.0, 0.02)
        pairs = [
            {"url": f"https://example.com/{index}.pdf", "expert": EXPERT, "band": "strong"}
            for index in range(5)
        ]

        stats, error = run_checks(self.pool, None, FakeOpenRouter(), pairs, 1, None)

        self.assertIsNone(error)
        self.assertTrue(stats["stopped_early"])
        self.assertEqual(stats["stopped_by"], "month")
        self.assertEqual(stats["asked"], 2)

    def test_check_unjudged_at_the_stop_amount_stores_no_pairs(self):
        self.set_limits(0.0, 0.0)
        with patch.object(sys, "argv", ["match_tool.py", "check-unjudged", "--max-cost", "1"]):
            args = parse_args()

        status = run_check_unjudged(self.pool, None, FakeOpenRouter(), {EXPERT: {}}, args)

        self.assertEqual(status, 1)
        self.assertEqual(self.count("match_checks"), 0)

    def test_read_at_the_stop_amount_stores_no_reading(self):
        self.set_limits(0.0, 0.0)
        with patch.object(sys, "argv", ["match_tool.py", "read", "--max-cost", "1"]):
            args = parse_args()

        status = run_read(self.pool, None, FakeOpenRouter(), {EXPERT: {}}, args)

        self.assertEqual(status, 1)
        self.assertEqual(self.count("readings"), 0)

    def test_a_check_unjudged_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()
        with patch.object(sys, "argv", ["match_tool.py", "check-unjudged", "--dry-run"]):
            args = parse_args()

        with self.assertLogs(level="WARNING") as captured:
            status = run_check_unjudged(self.pool, None, FakeOpenRouter(), {}, args)

        self.assertEqual(status, 0)
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_check_unjudged_dry_run_logs_the_month(self):
        with patch.object(sys, "argv", ["match_tool.py", "check-unjudged", "--dry-run"]):
            args = parse_args()

        with self.assertLogs(level="INFO") as captured:
            status = run_check_unjudged(self.pool, None, FakeOpenRouter(), {}, args)

        self.assertEqual(status, 0)
        self.assertIn("this month: $0.00 of $2000.00 spent", "\n".join(captured.output))

    def test_a_read_dry_run_does_not_expire_the_hold(self):
        self.add_expired_hold()
        with patch.object(sys, "argv", ["match_tool.py", "read", "--dry-run"]):
            args = parse_args()

        with self.assertLogs(level="WARNING") as captured:
            status = run_read(self.pool, None, FakeOpenRouter(), {}, args)

        self.assertEqual(status, 0)
        self.assertFalse(self.hold_is_unresolved())
        self.assertIn("expired", "\n".join(captured.output))

    def test_read_dry_run_logs_the_month(self):
        with patch.object(sys, "argv", ["match_tool.py", "read", "--dry-run"]):
            args = parse_args()

        with self.assertLogs(level="INFO") as captured:
            status = run_read(self.pool, None, FakeOpenRouter(), {}, args)

        self.assertEqual(status, 0)
        self.assertIn("this month: $0.00 of $2000.00 spent", "\n".join(captured.output))


if __name__ == "__main__":
    unittest.main()
