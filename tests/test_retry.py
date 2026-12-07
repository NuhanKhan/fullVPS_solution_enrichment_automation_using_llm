import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import (
    ESTIMATED_COST_PER_ROW,
    ESTIMATED_LLM_COST_PER_ROW,
    MISTRAL_OCR_COST_PER_PAGE,
    RETRY_MAX_ATTEMPTS,
)
from enrichment.db import apply_schema
from enrichment.export import export_run
from enrichment.format_output import build_output_rows
from enrichment.job_queue import (
    add_jobs,
    claim_job,
    create_run,
    finish_job,
    finish_run,
    get_run,
    run_jobs_for_retry,
    start_retry,
)
from enrichment.pipeline import (
    error_kind,
    is_retryable,
    prepare_retry,
    resume_run,
    retry_plan,
)
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.run_plan import pages_in_detail, retry_row_estimate
from main import finish_resumed_run, resume_existing_run, retry_failed_run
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
    http_error,
    native_text,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 6

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

LINK = "Complaint Link"
COST_PER_CALL = 0.01
BOARD_STATUS_COLUMN = 2
BOARD_PROGRESS_COLUMN = 4
BOARD_OUTPUT_COLUMN = 5
BOARD_HEADERS = HEADERS + ["Progress", "Output"]


def failed_download_row(row_index: int, url: str) -> list[dict]:
    return [{
        "row_index": row_index,
        "complaint_cell_value": url,
        "pdf_url": url,
        "download_error": "download: 404 Client Error: Not Found",
        "extract_error": "",
    }]


def failed_extract_row(row_index: int, url: str) -> list[dict]:
    return [{
        "row_index": row_index,
        "complaint_cell_value": url,
        "pdf_url": url,
        "download_error": "",
        "extract_error": "validate: reply has no attorneys list",
    }]


def failed_ocr_row(row_index: int, url: str) -> list[dict]:
    return [{
        "row_index": row_index,
        "complaint_cell_value": url,
        "pdf_url": url,
        "download_error": "ocr: 503 Service Unavailable",
        "extract_error": "",
    }]


def good_row(row_index: int, url: str) -> list[dict]:
    input_row = {"row_index": row_index, LINK: url}
    pdf_result = {"text": "complaint text", "source": "native", "error": None}
    extract = {"attorneys": [], "expert_fit": "not_fit"}
    return build_output_rows(EXPERT, input_row, LINK, pdf_result, extract, None)


def missing_fit_row(row_index: int, url: str) -> list[dict]:
    input_row = {"row_index": row_index, LINK: url}
    pdf_result = {"text": "complaint text", "source": "native", "error": None}
    extract = {"attorneys": []}
    return build_output_rows(EXPERT, input_row, LINK, pdf_result, extract, None)


# The expert prompt asks for expert_fit in its JSON structure, so a finished row without it
# is a failed row. The shared PROMPTS fixture asks for no structure at all.
FIT_PROMPTS = {
    **PROMPTS,
    "expert": 'Return EXACTLY this JSON structure:\n{"attorneys": [], "expert_fit": null}\n{{pdf_text}}',
    "fit_field": "expert_fit",
}


def make_job(status: str = "done", output_rows: list[dict] | None = None,
             error: str | None = None, url: str = "https://example.com/a.pdf",
             no_ocr: bool = False) -> dict:
    return {
        "status": status,
        "output_rows": output_rows,
        "error": error,
        "input_row": {"row_index": 2, LINK: url},
        "no_ocr": no_ocr,
    }


class TestIsRetryable(unittest.TestCase):

    def test_failed_ocr_row_is_retryable(self):
        job = make_job(output_rows=failed_ocr_row(2, "https://example.com/a.pdf"))

        self.assertTrue(is_retryable(job, ()))

    def test_row_whose_pdf_never_came_back_is_never_retryable(self):
        # The user's rule (2026-12-01): retry only rows whose PDF link really exists. A download that
        # failed (404, 500, a time-out) or an answer with no PDF in it proves no PDF, so it is left alone.
        for error in ("download: 404 Client Error: Not Found", "download: 500 Server Error",
                      "download: timed out", "strip: no %PDF marker found"):
            with self.subTest(error=error, where="output row"):
                rows = failed_download_row(2, "https://example.com/a.pdf")
                rows[0]["download_error"] = error
                self.assertFalse(is_retryable(make_job(output_rows=rows), ()))
            with self.subTest(error=error, where="jobs.error"):
                job = make_job(output_rows=failed_download_row(2, "https://example.com/a.pdf"), error=error)
                self.assertFalse(is_retryable(job, ()))

    def test_failure_after_the_pdf_came_back_is_retryable(self):
        for error in ("ocr: The read operation timed out", "native: timed out", "llm: empty reply",
                      "validate: attorneys is missing or not a list", "worker: row failed"):
            with self.subTest(error=error):
                job = make_job(output_rows=failed_extract_row(2, "https://example.com/a.pdf"), error=error)
                self.assertTrue(is_retryable(job, ()))

    def test_failed_ai_row_is_retryable(self):
        job = make_job(output_rows=failed_extract_row(2, "https://example.com/a.pdf"))

        self.assertTrue(is_retryable(job, ()))

    def test_crashed_worker_row_is_retryable(self):
        job = make_job(output_rows=None, error="worker: row failed")

        self.assertTrue(is_retryable(job, ()))

    def test_good_row_and_warning_are_not_retryable(self):
        good = make_job(output_rows=good_row(2, "https://example.com/a.pdf"))
        warning = make_job(output_rows=[{
            "row_index": 2,
            "download_error": "",
            "extract_error": "",
            "extract_warning": "outreach_one_liner was blank",
        }])

        self.assertFalse(is_retryable(good, ()))
        self.assertFalse(is_retryable(warning, ()))

    def test_finished_row_without_fit_is_retryable(self):
        job = make_job(output_rows=missing_fit_row(2, "https://example.com/a.pdf"))

        self.assertTrue(is_retryable(job, (), "expert_fit"))

    def test_finished_row_of_an_expert_without_fit_field_is_not(self):
        job = make_job(output_rows=missing_fit_row(2, "https://example.com/a.pdf"))

        self.assertFalse(is_retryable(job, (), None))

    def test_formsite_row_is_never_retryable(self):
        job = make_job(
            output_rows=failed_download_row(2, "https://formsite.com/form/1"),
            url="https://formsite.com/form/1",
        )

        self.assertFalse(is_retryable(job, ("formsite.com",)))

    def test_formsite_subdomain_is_never_retryable(self):
        job = make_job(
            output_rows=failed_download_row(2, "https://files.formsite.com/form/1"),
            url="https://files.formsite.com/form/1",
        )

        self.assertFalse(is_retryable(job, ("formsite.com",)))

    def test_link_that_only_mentions_formsite_is_retryable(self):
        url = "https://pdfserver.amlaw.com/a.pdf?from=formsite.com"
        job = make_job(output_rows=failed_ocr_row(2, url), url=url)

        self.assertTrue(is_retryable(job, ("formsite.com",)))

    def test_lookalike_host_is_retryable(self):
        url = "https://notformsite.com/a.pdf"
        job = make_job(output_rows=failed_ocr_row(2, url), url=url)

        self.assertTrue(is_retryable(job, ("formsite.com",)))

    def test_queued_row_is_not_retryable(self):
        job = make_job(status="queued", output_rows=failed_download_row(2, "https://example.com/a.pdf"))

        self.assertFalse(is_retryable(job, ()))

    def test_row_tried_three_times_is_not_retryable(self):
        job = make_job(output_rows=failed_download_row(2, "https://example.com/a.pdf"))
        job["attempts"] = RETRY_MAX_ATTEMPTS

        self.assertFalse(is_retryable(job, ()))

    def test_row_tried_twice_is_retryable(self):
        job = make_job(output_rows=failed_ocr_row(2, "https://example.com/a.pdf"))
        job["attempts"] = RETRY_MAX_ATTEMPTS - 1

        self.assertTrue(is_retryable(job, ()))

    def test_old_job_without_attempts_is_retryable(self):
        job = make_job(output_rows=failed_ocr_row(2, "https://example.com/a.pdf"))

        self.assertNotIn("attempts", job)
        self.assertTrue(is_retryable(job, ()))

    def test_a_no_ocr_row_is_never_retryable(self):
        job = make_job(
            output_rows=failed_ocr_row(2, "https://example.com/a.pdf"),
            error="ocr: scan not read (--claims-filter)",
            no_ocr=True,
        )

        self.assertFalse(is_retryable(job, ()))

    def test_a_no_ocr_row_that_failed_for_another_reason_is_retryable(self):
        for error in ("validate: attorneys is missing or not a list", "llm: empty reply",
                      "native: timed out"):
            with self.subTest(error=error):
                job = make_job(
                    output_rows=failed_extract_row(2, "https://example.com/a.pdf"),
                    error=error, no_ocr=True,
                )

                self.assertTrue(is_retryable(job, ()))


class TestErrorKind(unittest.TestCase):

    def test_an_error_is_kept_up_to_its_second_colon(self):
        self.assertEqual(error_kind("download: 404 Client Error: Not Found"), "download: 404 Client Error")

    def test_an_error_with_one_colon_is_kept_whole(self):
        self.assertEqual(error_kind("validate: reply has no attorneys list"),
                         "validate: reply has no attorneys list")

    def test_a_link_is_removed(self):
        kind = error_kind("download: could not reach https://example.com/a.pdf: connection refused")

        self.assertNotIn("https://", kind)
        self.assertNotIn("example.com", kind)
        self.assertIn("<link>", kind)


class TestPagesInDetail(unittest.TestCase):

    def test_pages_are_read_from_the_detail(self):
        self.assertEqual(pages_in_detail("84 pages, 84 chars"), 84)
        self.assertEqual(pages_in_detail("1,204 pages, 1,204 chars"), 1204)
        self.assertEqual(pages_in_detail("84 pages, 84 chars, waited 3.2 s"), 84)
        self.assertIsNone(pages_in_detail("84 chars"))
        self.assertIsNone(pages_in_detail("saved text reused"))
        self.assertIsNone(pages_in_detail(""))
        self.assertIsNone(pages_in_detail(None))


class TestRetryRowEstimate(unittest.TestCase):

    def test_scan_estimate_uses_pages(self):
        estimate = retry_row_estimate("ocr: 503 Service Unavailable", 84)

        self.assertAlmostEqual(estimate, 84 * MISTRAL_OCR_COST_PER_PAGE + ESTIMATED_LLM_COST_PER_ROW)

    def test_scan_without_pages_uses_the_flat_estimate(self):
        self.assertEqual(retry_row_estimate("ocr: 503 Service Unavailable", None), ESTIMATED_COST_PER_ROW)

    def test_ai_failure_uses_the_ai_estimate(self):
        for prefix in ("llm", "parse", "validate", "prompt"):
            self.assertEqual(retry_row_estimate(f"{prefix}: reply was cut off", None),
                             ESTIMATED_LLM_COST_PER_ROW)
            self.assertEqual(retry_row_estimate(f"{prefix}: reply was cut off", 84),
                             ESTIMATED_LLM_COST_PER_ROW)

    def test_other_failure_uses_the_flat_estimate(self):
        self.assertEqual(retry_row_estimate("download: 404 Client Error", 84), ESTIMATED_COST_PER_ROW)
        self.assertEqual(retry_row_estimate(None, None), ESTIMATED_COST_PER_ROW)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class RetryBase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

        patchers = [
            patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.board_runner.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.get_pdf_text", side_effect=native_text),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def row(self, row_index: int) -> dict:
        return {"row_index": row_index, LINK: f"https://example.com/{row_index}.pdf"}

    def make_finished_run(self, results: list[tuple], settings: dict | None = None,
                          expert: str = EXPERT) -> int:
        """results holds (output_rows, error, cost) per row, in row order."""

        stored_settings = settings
        if stored_settings is None:
            stored_settings = {"lookup_enabled": False, "prompt_change": "stop"}
        run_id, error = create_run(self.pool, "file-0", "Final", None, expert, stored_settings)
        self.assertIsNone(error)
        rows = [self.row(2 + offset) for offset in range(len(results))]
        added, error = add_jobs(self.pool, run_id, rows)
        self.assertIsNone(error)
        self.assertEqual(added, len(rows))
        for output_rows, job_error, cost in results:
            job, claim_error = claim_job(self.pool, run_id)
            self.assertIsNone(claim_error)
            finished, finish_error = finish_job(self.pool, job["id"], output_rows, cost, job_error)
            self.assertIsNone(finish_error)
            self.assertTrue(finished)
        finished, error = finish_run(self.pool, run_id, "finished")
        self.assertIsNone(error)
        self.assertTrue(finished)
        return run_id

    def retry(self, service, run_id: int, openrouter: FakeOpenRouter | None = None,
              workers: int = 1, max_cost: float | None = None,
              dry_run: bool = False) -> tuple[dict | None, str | None]:
        return retry_failed_run(
            service, self.pool, None, openrouter or FakeOpenRouter(), run_id, workers,
            max_cost, dry_run, self.tmp_dir.name,
        )

    def jobs(self, run_id: int) -> list[dict]:
        jobs, error = run_jobs_for_retry(self.pool, run_id)
        self.assertIsNone(error)
        return jobs

    def job_rows(self, run_id: int) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT row_index, status, output_rows, cost, error, finished_at "
                "FROM jobs WHERE run_id = %s ORDER BY row_index",
                (run_id,),
            ).fetchall()

    def step_cost(self, job_id: int) -> float:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT coalesce(sum(cost), 0) FROM job_steps WHERE job_id = %s", (job_id,)
            ).fetchone()
        return float(row[0])

    def run_status(self, run_id: int) -> str:
        run, error = get_run(self.pool, run_id)
        self.assertIsNone(error)
        return run["status"]

    def make_service(self, run_id: int) -> FakeService:
        tab = f"Output run {run_id}"
        return FakeService({"file-0": {"Final": complaint_rows(3, "file-0"), tab: []}})

    def export_original(self, service: FakeService, run_id: int) -> None:
        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)
        self.assertIsNone(error)
        self.assertEqual(result["tab"], f"Output run {run_id}")

    def tab(self, service: FakeService, title: str) -> list[list]:
        return service.sheets["file-0"][title]

    def add_failed_extract_step(self, run_id: int, job_id: int, cost: float) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail) VALUES (%s, %s, 1, 'extract', 'failed', now(), 10, %s, %s)",
                (run_id, job_id, cost, "validate: reply has no attorneys list"),
            )

    def add_native_step(self, run_id: int, job_id: int, detail: str, status: str = "ok") -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail) VALUES (%s, %s, 1, 'native_text', %s, now(), 10, 0, %s)",
                (run_id, job_id, status, detail),
            )

    def set_attempts(self, run_id: int, row_index: int, attempts: int) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE jobs SET attempts = %s WHERE run_id = %s AND row_index = %s",
                (attempts, run_id, row_index),
            )


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRetryRun(RetryBase):

    def test_only_failed_rows_are_processed_again(self):
        openrouter = FakeOpenRouter()
        run_id = self.make_finished_run([
            (good_row(2, "https://example.com/2.pdf"), None, COST_PER_CALL),
            (failed_ocr_row(3, "https://example.com/3.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
            (good_row(4, "https://example.com/4.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)

        summary, error = self.retry(service, run_id, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["done", "done", "done"])

    def test_retry_fixes_the_row_and_exports(self):
        run_id = self.make_finished_run([
            (missing_fit_row(2, "https://example.com/2.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)

        with patch("enrichment.pipeline.load_prompts", return_value=(FIT_PROMPTS, None)):
            summary, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        job = self.job_rows(run_id)[0]
        self.assertEqual(job[1], "done")
        self.assertIsNone(job[4])
        self.assertEqual(job[2][0]["expert_fit"], "not_fit")
        table = self.tab(service, f"Output run {run_id}")
        self.assertEqual(table[1][table[0].index("expert_fit")], "not_fit")

    def test_good_rows_keep_output_cost_and_time(self):
        run_id = self.make_finished_run([
            (good_row(2, "https://example.com/2.pdf"), None, COST_PER_CALL),
            (failed_ocr_row(3, "https://example.com/3.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        before = self.job_rows(run_id)[0]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        after = self.job_rows(run_id)[0]
        self.assertEqual(after[2], before[2])
        self.assertAlmostEqual(float(after[3]), float(before[3]))
        self.assertEqual(after[5], before[5])

    def test_cost_of_a_retried_row_is_added(self):
        run_id = self.make_finished_run([
            (failed_extract_row(2, "https://example.com/2.pdf"),
             "validate: reply has no attorneys list", 0.004),
        ])
        service = self.make_service(run_id)

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertAlmostEqual(float(self.job_rows(run_id)[0][3]), 0.004 + COST_PER_CALL)

    def test_job_costs_equal_step_costs_after_a_retry(self):
        run_id = self.make_finished_run([
            (failed_extract_row(2, "https://example.com/2.pdf"),
             "validate: reply has no attorneys list", 0.004),
        ])
        service = self.make_service(run_id)
        job = self.jobs(run_id)[0]
        self.add_failed_extract_step(run_id, job["id"], 0.004)

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertAlmostEqual(float(self.job_rows(run_id)[0][3]), self.step_cost(job["id"]))

    def test_error_is_cleared_when_the_retry_works(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertIsNone(self.job_rows(run_id)[0][4])

    def test_row_that_fails_again_stays_failed(self):
        run_id = self.make_finished_run([
            (failed_extract_row(2, "https://example.com/2.pdf"),
             "validate: reply has no attorneys list", COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        openrouter = FakeOpenRouter(reply={"attorneys": "not a list"})

        summary, error = self.retry(service, run_id, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        self.assertTrue(self.job_rows(run_id)[0][4].startswith("validate:"))

    def test_retry_of_an_unfinished_run_is_refused(self):
        run_id = self.make_finished_run([])
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET status = 'running' WHERE id = %s", (run_id,))
        openrouter = FakeOpenRouter()

        summary, error = self.retry(FakeService(), run_id, openrouter=openrouter)

        self.assertIsNone(summary)
        self.assertIn("--resume", error)
        self.assertEqual(openrouter.calls, 0)

    def test_retry_with_nothing_to_do_changes_nothing(self):
        run_id = self.make_finished_run([
            (good_row(2, "https://example.com/2.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        before = self.job_rows(run_id)

        summary, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["retryable"], 0)
        self.assertEqual(service.writes, [])
        self.assertEqual(self.job_rows(run_id), before)
        self.assertEqual(self.run_status(run_id), "finished")

    def test_dry_run_changes_nothing_and_counts_per_error(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
            (failed_extract_row(3, "https://example.com/3.pdf"),
             "validate: reply has no attorneys list", COST_PER_CALL),
            (good_row(4, "https://example.com/4.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        before = self.job_rows(run_id)
        openrouter = FakeOpenRouter()

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.retry(service, run_id, openrouter=openrouter, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["retryable"], 2)
        self.assertEqual(summary["kinds"], {
            "ocr: 503 Service Unavailable": 1,
            "validate: reply has no attorneys list": 1,
        })
        self.assertAlmostEqual(summary["estimated_cost_usd"],
                               ESTIMATED_COST_PER_ROW + ESTIMATED_LLM_COST_PER_ROW)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(service.writes, [])
        self.assertEqual(self.job_rows(run_id), before)
        output = "\n".join(captured.output)
        self.assertNotIn("https://", output)

    def test_retry_respects_max_cost_and_can_be_resumed(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), None, 0.0),
            (failed_ocr_row(3, "https://example.com/3.pdf"), None, 0.0),
            (failed_ocr_row(4, "https://example.com/4.pdf"), None, 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)

        summary, error = self.retry(service, run_id, max_cost=COST_PER_CALL)

        self.assertIsNone(error)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(self.run_status(run_id), "stopped")
        self.assertEqual(summary["jobs_left"], 2)

        summary, error = resume_existing_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None, self.tmp_dir.name,
        )
        summary, error = finish_resumed_run(service, self.pool, summary, error, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["done", "done", "done"])

    def test_killed_retry_keeps_the_old_rows_and_resumes(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
            (good_row(3, "https://example.com/3.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        job = self.jobs(run_id)[0]
        old_output = job["output_rows"]
        env = {
            **os.environ,
            "RETRY_CRASH_DATABASE_URL": TEST_DATABASE_URL,
            "RETRY_CRASH_RUN_ID": str(run_id),
            "RETRY_CRASH_JOB_IDS": str(job["id"]),
        }

        completed = subprocess.run(
            [sys.executable, "-m", "tests.retry_crash_child"],
            env=env, timeout=60, capture_output=True, text=True, check=False,
        )

        self.assertEqual(completed.returncode, 7, completed.stderr)
        crashed = self.job_rows(run_id)[0]
        self.assertEqual(crashed[1], "working")
        self.assertEqual(crashed[2], old_output)
        self.assertEqual(crashed[4], "ocr: 503 Service Unavailable")
        self.assertAlmostEqual(float(crashed[3]), 0.0)

        summary, error = resume_existing_run(
            self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None, self.tmp_dir.name,
        )
        summary, error = finish_resumed_run(service, self.pool, summary, error, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(self.run_status(run_id), "finished")
        jobs = self.job_rows(run_id)
        self.assertEqual(jobs[0][1], "done")
        self.assertIsNone(jobs[0][4])
        self.assertEqual(jobs[1][2], good_row(3, "https://example.com/3.pdf"))

    def test_retry_refused_while_another_process_holds_the_run(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        held, lock_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(lock_error)
        self.addCleanup(release_run_lock, held)
        openrouter = FakeOpenRouter()

        summary, error = self.retry(service, run_id, openrouter=openrouter)

        self.assertIsNone(summary)
        self.assertIn("another process", error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.run_status(run_id), "finished")

    def test_start_retry_with_a_missing_job_changes_nothing(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        job = self.jobs(run_id)[0]
        before = self.job_rows(run_id)

        queued, error = start_retry(self.pool, run_id, [job["id"], 999999])

        self.assertIsNone(queued)
        self.assertTrue(error.startswith("db: start retry:"))
        self.assertEqual(self.job_rows(run_id), before)
        self.assertEqual(self.run_status(run_id), "finished")

    def test_row_fixed_by_another_retry_before_the_lock_is_not_put_back(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        stale_plan, error = retry_plan(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual(len(stale_plan["jobs"]), 1)
        job = stale_plan["jobs"][0]
        finish_job(self.pool, job["id"], good_row(2, "https://example.com/2.pdf"), COST_PER_CALL, None)

        prepared, error = prepare_retry(self.pool, service, run_id)

        self.assertIsNone(error)
        self.assertEqual(prepared["jobs"], [])
        self.assertIsNone(prepared["lock_connection"])
        jobs = self.job_rows(run_id)
        self.assertEqual(jobs[0][1], "done")
        self.assertEqual(jobs[0][2], good_row(2, "https://example.com/2.pdf"))
        self.assertEqual(self.run_status(run_id), "finished")

    def test_run_is_not_set_running_when_nothing_is_left_to_retry_under_the_lock(self):
        run_id = self.make_finished_run([
            (good_row(2, "https://example.com/2.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)

        prepared, error = prepare_retry(self.pool, service, run_id)

        self.assertIsNone(error)
        self.assertEqual(prepared["jobs"], [])
        self.assertIsNone(prepared["lock_connection"])
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(service.writes, [])

    def test_lock_is_held_from_put_back_to_the_last_row(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        prepared, error = prepare_retry(self.pool, service, run_id)
        self.assertIsNone(error)
        self.assertEqual(prepared["queued"], 1)
        lock_connection = prepared["lock_connection"]
        self.assertIsNotNone(lock_connection)
        self.addCleanup(release_run_lock, lock_connection)

        second, lock_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(second)
        self.assertIn("another process", lock_error)

        seen = []

        def locked_process_row(*args, **kwargs) -> tuple[list[dict], float]:
            other, other_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
            seen.append(other_error)
            if other is not None:
                release_run_lock(other)
            return (good_row(2, "https://example.com/2.pdf"), COST_PER_CALL)

        with patch("enrichment.pipeline.process_row", side_effect=locked_process_row):
            summary, error = resume_existing_run(
                self.pool, service, None, FakeOpenRouter(), run_id, None, 1, None,
                self.tmp_dir.name, lock_connection=lock_connection,
            )

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(len(seen), 1)
        self.assertIn("another process", seen[0])
        still_held, still_held_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(still_held)
        self.assertIn("another process", still_held_error)

        release_run_lock(lock_connection)
        free, free_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(free_error)
        self.assertIsNotNone(free)
        release_run_lock(free)

    def test_lock_is_released_when_the_retry_fails(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)

        with patch("enrichment.pipeline.start_retry", return_value=(None, "db: start retry: boom")):
            summary, error = self.retry(service, run_id)

        self.assertIsNone(summary)
        self.assertIn("boom", error)
        free, free_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(free_error)
        self.assertIsNotNone(free)
        release_run_lock(free)

    def test_plain_resume_still_takes_its_own_lock(self):
        run_id, error = create_run(
            self.pool, "file-0", "Final", None, EXPERT,
            {"lookup_enabled": False, "prompt_change": "stop"},
        )
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, [self.row(2)])
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        finish_run(self.pool, run_id, "stopped")

        summary, error = resume_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        free, free_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(free_error)
        self.assertIsNotNone(free)
        release_run_lock(free)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRetryPlanEstimate(RetryBase):

    def test_plan_adds_the_rows_up(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), "ocr: 503 Service Unavailable", 0.0),
            (failed_extract_row(3, "https://example.com/3.pdf"),
             "validate: reply has no attorneys list", 0.002),
            (failed_ocr_row(4, "https://example.com/4.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        self.add_native_step(run_id, self.jobs(run_id)[0]["id"], "84 pages, 84 chars")

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        expected = (84 * MISTRAL_OCR_COST_PER_PAGE + ESTIMATED_LLM_COST_PER_ROW
                    + ESTIMATED_LLM_COST_PER_ROW + ESTIMATED_COST_PER_ROW)
        self.assertAlmostEqual(plan["estimated_cost_usd"], round(expected, 4))

    def test_plan_estimate_counts_ocr_as_free_with_the_local_backend(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), "ocr: scan not read", 0.0),
            (failed_extract_row(3, "https://example.com/3.pdf"),
             "validate: reply has no attorneys list", 0.002),
        ])
        self.add_native_step(run_id, self.jobs(run_id)[0]["id"], "84 pages, 84 chars")

        with patch("enrichment.pipeline.OCR_BACKEND", "local"):
            plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        expected = ESTIMATED_LLM_COST_PER_ROW + ESTIMATED_LLM_COST_PER_ROW
        self.assertAlmostEqual(plan["estimated_cost_usd"], round(expected, 4))
        self.assertAlmostEqual(plan["largest"]["cost"], ESTIMATED_LLM_COST_PER_ROW)

    def test_plan_names_the_largest_row(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), "ocr: 503 Service Unavailable", 0.0),
            (failed_extract_row(3, "https://example.com/3.pdf"),
             "validate: reply has no attorneys list", 0.002),
        ])
        self.add_native_step(run_id, self.jobs(run_id)[0]["id"], "84 pages, 84 chars")

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(plan["largest"]["row_index"], 2)
        self.assertEqual(plan["largest"]["pages"], 84)
        self.assertAlmostEqual(plan["largest"]["cost"], 84 * MISTRAL_OCR_COST_PER_PAGE + ESTIMATED_LLM_COST_PER_ROW)

        service = self.make_service(run_id)
        with self.assertLogs(level="INFO") as captured:
            summary, error = self.retry(service, run_id, dry_run=True)

        self.assertIsNone(error)
        output = "\n".join(captured.output)
        self.assertIn("largest: row 2, about $0.18 (84 page scan)", output)
        self.assertEqual(summary["largest"]["row_index"], 2)

    def test_largest_row_is_called_a_scan_only_when_its_scan_failed(self):
        # The page count is recorded for every PDF, also for one whose AI answer failed
        run_id = self.make_finished_run([
            (failed_extract_row(2, "https://example.com/2.pdf"), "llm: model returned an empty reply", 0.0878),
        ])
        self.add_native_step(run_id, self.jobs(run_id)[0]["id"], "109 pages, 18,837 chars")

        with self.assertLogs(level="INFO") as captured:
            _, error = self.retry(self.make_service(run_id), run_id, dry_run=True)

        self.assertIsNone(error)
        output = "\n".join(captured.output)
        self.assertIn("largest: row 2, about $0.01", output)
        self.assertNotIn("page scan", output)

    def test_old_run_without_steps_still_plans(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), "ocr: 503 Service Unavailable", 0.0),
        ])

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(len(plan["jobs"]), 1)
        self.assertIsNone(plan["jobs"][0]["native_text"])
        self.assertAlmostEqual(plan["estimated_cost_usd"], ESTIMATED_COST_PER_ROW)
        self.assertEqual(plan["largest"]["row_index"], 2)
        self.assertIsNone(plan["largest"]["pages"])

    def test_newest_native_text_detail_is_used(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), "ocr: 503 Service Unavailable", 0.0),
        ])
        job_id = self.jobs(run_id)[0]["id"]
        self.add_native_step(run_id, job_id, "84 pages, 84 chars")
        self.add_native_step(run_id, job_id, "2 pages, 1,000 chars")
        self.add_native_step(run_id, job_id, "84 pages, 84 chars", status="failed")

        jobs, error = run_jobs_for_retry(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(jobs[0]["native_text"], "2 pages, 1,000 chars")

    def test_row_without_fit_tried_three_times_is_left_out(self):
        run_id = self.make_finished_run([
            (missing_fit_row(2, "https://example.com/2.pdf"), None, 0.0),
        ])
        self.set_attempts(run_id, 2, RETRY_MAX_ATTEMPTS)

        with patch("enrichment.pipeline.load_prompts", return_value=(FIT_PROMPTS, None)):
            plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(plan["jobs"], [])
        self.assertEqual(plan["left_out"], 1)

    def test_left_out_rows_are_counted_in_the_dry_run(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
            (failed_ocr_row(3, "https://example.com/3.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        self.set_attempts(run_id, 3, RETRY_MAX_ATTEMPTS)
        service = self.make_service(run_id)

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.retry(service, run_id, dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["retryable"], 1)
        self.assertEqual(summary["left_out"], 1)
        self.assertEqual([job["row_index"] for job in self.plan_jobs(run_id)], [2])
        self.assertIn("1 row was left out", "\n".join(captured.output))

    def plan_jobs(self, run_id: int) -> list[dict]:
        plan, error = retry_plan(self.pool, run_id)
        self.assertIsNone(error)
        return plan["jobs"]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRetrySheetAndBoard(RetryBase):

    def edited_tab(self, service: FakeService, title: str) -> None:
        service.sheets["file-0"][title][1][0] = "sorted by hand"

    def test_unedited_tab_is_written_again(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        before = [list(row) for row in self.tab(service, tab)]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertIn(tab, service.sheets["file-0"])
        self.assertEqual(len(service.sheets["file-0"]), 2)
        self.assertNotEqual(self.tab(service, tab), before)
        self.assertEqual(str(self.tab(service, tab)[1][0]), "2")
        run, _ = get_run(self.pool, run_id)
        self.assertEqual(run["output_tab"], None)

    def test_edited_tab_is_left_alone_and_a_new_tab_is_used(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        self.edited_tab(service, tab)
        before = [list(row) for row in self.tab(service, tab)]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(self.tab(service, tab), before)
        new_tab = f"Output run {run_id} retry 1"
        self.assertIn(new_tab, service.sheets["file-0"])
        self.assertEqual(str(self.tab(service, new_tab)[1][0]), "2")
        run, _ = get_run(self.pool, run_id)
        self.assertEqual(run["output_tab"], new_tab)

    def test_sorted_tab_counts_as_edited(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"), None, 0.0),
            (good_row(3, "https://example.com/3.pdf"), None, COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        rows = service.sheets["file-0"][tab]
        rows[1], rows[2] = rows[2], rows[1]
        before = [list(row) for row in rows]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(self.tab(service, tab), before)
        self.assertIn(f"Output run {run_id} retry 1", service.sheets["file-0"])

    def test_missing_tab_uses_a_new_tab(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        del service.sheets["file-0"][tab]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        new_tab = f"Output run {run_id} retry 1"
        self.assertIn(new_tab, service.sheets["file-0"])
        run, _ = get_run(self.pool, run_id)
        self.assertEqual(run["output_tab"], new_tab)

    def test_a_retry_with_fewer_rows_rewrites_the_tab_and_clears_the_old_rows_below(self):
        old_rows = failed_ocr_row(2, "https://example.com/2.pdf")
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        run_id = self.make_finished_run([
            (old_rows, "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        self.assertEqual(len(self.tab(service, tab)), 4)

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(list(service.sheets["file-0"]), ["Final", tab])
        table = self.tab(service, tab)
        self.assertEqual(len(table), 2)
        self.assertEqual(str(table[1][0]), "2")
        self.assertEqual(table[1][table[0].index("download_error")], "")
        run, _ = get_run(self.pool, run_id)
        self.assertEqual(run["output_tab"], None)

    def test_a_shorter_retry_clears_only_after_the_new_table_is_written(self):
        old_rows = failed_ocr_row(2, "https://example.com/2.pdf")
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        run_id = self.make_finished_run([
            (old_rows, "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        service.writes.clear()

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        kinds = [write["values"] == "clear" for write in service.writes if tab in write["range"]]
        self.assertTrue(kinds)
        self.assertFalse(kinds[0])
        self.assertTrue(kinds[-1])

    def test_a_failed_clear_is_an_export_error(self):
        old_rows = failed_ocr_row(2, "https://example.com/2.pdf")
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        run_id = self.make_finished_run([
            (old_rows, "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)

        def refuse_clear(kind: str, range_name: str, values: list | None) -> None:
            if kind == "clear":
                raise http_error()

        service.on_request = refuse_clear

        with self.assertLogs(level="ERROR") as captured:
            self.retry(service, run_id)

        output = "\n".join(captured.output)
        self.assertIn("export: clear", output)
        self.assertIn(f"retry with --export {run_id}", output)

    def test_a_tab_edited_while_the_retry_runs_is_left_alone(self):
        old_rows = failed_extract_row(2, "https://example.com/2.pdf")
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        run_id = self.make_finished_run([
            (old_rows, "validate: reply has no attorneys list", COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        openrouter = FakeOpenRouter()
        completions = openrouter.chat.completions
        answer = completions.create

        def edit_then_answer(**kwargs):
            self.edited_tab(service, tab)
            return answer(**kwargs)

        completions.create = edit_then_answer
        before_retry = [list(row) for row in self.tab(service, tab)]

        _, error = self.retry(service, run_id, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(completions.calls, 1)
        edited = self.tab(service, tab)
        self.assertEqual(len(edited), len(before_retry))
        self.assertEqual(edited[1][0], "sorted by hand")
        new_tab = f"Output run {run_id} retry 1"
        self.assertIn(new_tab, service.sheets["file-0"])
        run, _ = get_run(self.pool, run_id)
        self.assertEqual(run["output_tab"], new_tab)

    def test_a_shorter_retry_on_an_edited_tab_still_uses_a_new_tab(self):
        old_rows = failed_ocr_row(2, "https://example.com/2.pdf")
        old_rows.append({"row_index": 2, "download_error": "", "extract_error": ""})
        run_id = self.make_finished_run([
            (old_rows, "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        self.edited_tab(service, tab)
        before = [list(row) for row in self.tab(service, tab)]

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(self.tab(service, tab), before)
        self.assertEqual(len(self.tab(service, f"Output run {run_id} retry 1")), 2)

    def test_second_retry_uses_the_next_free_name(self):
        run_id = self.make_finished_run([
            (failed_extract_row(2, "https://example.com/2.pdf"),
             "validate: reply has no attorneys list", COST_PER_CALL),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)
        tab = f"Output run {run_id}"
        self.edited_tab(service, tab)
        failing = FakeOpenRouter(reply={"attorneys": "not a list"})

        _, error = self.retry(service, run_id, openrouter=failing)
        self.assertIsNone(error)
        first_retry = f"Output run {run_id} retry 1"
        self.assertIn(first_retry, service.sheets["file-0"])
        self.edited_tab(service, first_retry)

        _, error = self.retry(service, run_id)

        self.assertIsNone(error)
        second_retry = f"Output run {run_id} retry 2"
        self.assertIn(second_retry, service.sheets["file-0"])
        self.assertEqual(str(self.tab(service, second_retry)[1][0]), "2")

    def board_service(self, run_id: int) -> FakeService:
        rows = [list(BOARD_HEADERS), [LABEL, "Open file", "IN PROGRESS", "2026-11-20", "", ""]]
        links = {(BOARD_SHEET, BOARD_TAB, 1, 1): "https://docs.google.com/spreadsheets/d/file-0/edit"}
        sheets = {
            BOARD_SHEET: {BOARD_TAB: rows},
            "file-0": {"Final": complaint_rows(1, "file-0")},
        }
        service = FakeService(sheets, links)
        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)
        self.assertIsNone(error)
        self.assertEqual(result["tab"], f"Output run {run_id}")
        return service

    def board_settings(self) -> dict:
        return {"sheet_id": BOARD_SHEET, "tab": BOARD_TAB, "row_index": 2, "expert_label": LABEL}

    def test_board_row_ends_done_with_the_right_link(self):
        settings = {
            "lookup_enabled": False,
            "prompt_change": "stop",
            "board": self.board_settings(),
        }
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ], settings=settings)
        service = self.board_service(run_id)
        tab = f"Output run {run_id}"
        self.edited_tab(service, tab)

        summary, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        board_rows = service.sheets[BOARD_SHEET][BOARD_TAB]
        self.assertEqual(board_rows[1][BOARD_STATUS_COLUMN], "DONE")
        self.assertEqual(board_rows[1][BOARD_PROGRESS_COLUMN], f"run {run_id}: 1 rows, $0.01")
        link = board_rows[1][BOARD_OUTPUT_COLUMN]
        new_tab = f"Output run {run_id} retry 1"
        gid = service.gids[("file-0", new_tab)]
        self.assertIn(f"#gid={gid}", link)

    def test_plain_run_without_board_is_retried_and_exported(self):
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: 503 Service Unavailable", 0.0),
        ])
        service = self.make_service(run_id)
        self.export_original(service, run_id)

        summary, error = self.retry(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        tab = f"Output run {run_id}"
        table = self.tab(service, tab)
        self.assertEqual(str(table[1][0]), "2")
        self.assertEqual(table[1][table[0].index("download_error")], "")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestNoOcrRetry(RetryBase):

    def make_three_failures(self) -> int:
        run_id = self.make_finished_run([
            (failed_ocr_row(2, "https://example.com/2.pdf"),
             "ocr: scan not read (--claims-filter)", 0.0),
            (failed_download_row(3, "https://formsite.com/form/3"),
             "download: 404 Client Error: Not Found", 0.0),
            (failed_extract_row(4, "https://example.com/4.pdf"),
             "validate: reply has no attorneys list", COST_PER_CALL),
        ])
        with self.pool.connection() as conn:
            conn.execute("UPDATE jobs SET no_ocr = true WHERE run_id = %s AND row_index = 2", (run_id,))
            conn.execute(
                "UPDATE jobs SET input_row = jsonb_set(input_row, '{Complaint Link}', to_jsonb(%s::text)) "
                "WHERE run_id = %s AND row_index = 3",
                ("https://formsite.com/form/3", run_id),
            )
        return run_id

    def test_a_no_ocr_row_is_counted_on_its_own_and_not_retried(self):
        run_id = self.make_three_failures()

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual([job["row_index"] for job in plan["jobs"]], [4])
        self.assertEqual(plan["scan_not_read"], 1)
        self.assertEqual(plan["left_out"], 0)

    def test_a_no_ocr_row_with_an_ai_failure_is_retried_and_keeps_no_ocr(self):
        run_id = self.make_three_failures()
        with self.pool.connection() as conn:
            conn.execute("UPDATE jobs SET no_ocr = true WHERE run_id = %s AND row_index = 4", (run_id,))

        plan, error = retry_plan(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual([job["row_index"] for job in plan["jobs"]], [4])
        self.assertEqual(plan["scan_not_read"], 1)

        service = self.make_service(run_id)
        prepared, error = prepare_retry(self.pool, service, run_id)
        self.assertIsNone(error)
        release_run_lock(prepared["lock_connection"])
        self.assertEqual(prepared["queued"], 1)
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual(job["row_index"], 4)
        self.assertIs(job["no_ocr"], True)

    def test_a_no_ocr_row_out_of_attempts_is_left_out_not_a_scan(self):
        run_id = self.make_three_failures()
        with self.pool.connection() as conn:
            conn.execute("UPDATE jobs SET no_ocr = true, attempts = 3 WHERE run_id = %s AND row_index = 4",
                         (run_id,))

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(plan["jobs"], [])
        self.assertEqual(plan["scan_not_read"], 1)
        self.assertEqual(plan["left_out"], 1)

    def test_the_dry_run_names_the_no_ocr_rows_and_the_attempted_rows_apart(self):
        run_id = self.make_three_failures()
        service = self.make_service(run_id)

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.retry(service, run_id, dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["retryable"], 1)
        self.assertEqual(summary["scan_not_read"], 1)
        self.assertEqual(summary["left_out"], 0)
        output = "\n".join(captured.output)
        self.assertIn("1 row was left out, its scan was not read (--claims-filter)", output)
        self.assertNotIn("already tried", output)
