import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import MATCH_RUN_EXPERT
from enrichment.db import apply_schema
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_job, finish_run
from main import export_after_run, finish_resumed_run, parse_args, resume_existing_run
from main import main as run_main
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

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 6

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

STATUS_COLUMN = 2
PROGRESS_COLUMN = 4
OUTPUT_COLUMN = 5

BOARD_HEADERS = HEADERS + ["Progress", "Output"]


class TestExportAfterRun(unittest.TestCase):

    def test_unfinished_run_is_not_exported(self):
        summary = {"run_id": 7, "processed": 3, "jobs_left": 4}

        with patch("main.export_run") as export, self.assertLogs(level="WARNING") as captured:
            result = export_after_run(None, None, summary)

        self.assertIsNone(result)
        export.assert_not_called()
        self.assertIn("run 7: 4 jobs left, not exported yet, continue with --resume 7",
                      "\n".join(captured.output))

    def test_finished_run_is_exported(self):
        summary = {"run_id": 7, "processed": 3, "jobs_left": 0}
        exported = {"rows": 4, "csv_path": "output/run_7.csv", "tab": "Output run 7"}

        with patch("main.export_run", return_value=(exported, None)) as export:
            result = export_after_run(None, None, summary)

        export.assert_called_once()
        self.assertEqual(result, exported)

    def test_summary_without_jobs_left_is_not_exported(self):
        summary = {"run_id": 7, "processed": 3, "status": "done"}

        with patch("main.export_run") as export:
            result = export_after_run(None, None, summary)

        self.assertIsNone(result)
        export.assert_not_called()

    def test_dry_run_summary_is_not_exported(self):
        summary = {"dry_run": True, "rows": 3}

        with patch("main.export_run") as export:
            result = export_after_run(None, None, summary)

        self.assertIsNone(result)
        export.assert_not_called()


class TestResumeDispatch(unittest.TestCase):

    def test_old_run_without_board_settings_resumes_as_before(self):
        run = {"id": 3, "settings": {"lookup_enabled": False, "prompt_change": "stop"}}

        with patch("main.get_run", return_value=(run, None)), \
                patch("main.resume_run", return_value=({"run_id": 3}, None)) as plain, \
                patch("main.resume_board_run") as board_resume:
            summary, error = resume_existing_run(None, None, None, None, 3, None, 1, None, "output")

        self.assertIsNone(error)
        self.assertEqual(summary, {"run_id": 3})
        plain.assert_called_once()
        board_resume.assert_not_called()

    def test_resume_of_a_match_run_takes_the_match_path(self):
        run = {"id": 3, "expert": MATCH_RUN_EXPERT,
               "settings": {"lookup_enabled": False, "prompt_change": "stop"}}

        with patch("main.get_run", return_value=(run, None)), \
                patch("main.resume_run") as plain, \
                patch("main.resume_match_run", return_value=({"run_id": 3}, None)) as match:
            summary, error = resume_existing_run("pool", "service", "mistral", "openrouter", 3, "x", 4, 2.5,
                                                 "output", lock_connection="lock")

        self.assertIsNone(error)
        self.assertEqual(summary, {"run_id": 3})
        plain.assert_not_called()
        self.assertEqual(match.call_args.args, ("pool", "mistral", "openrouter", 3, "x", 4, 2.5))
        self.assertEqual(match.call_args.kwargs, {"lock_connection": "lock"})

    def test_board_run_resumes_with_its_board_row(self):
        board_row = {"sheet_id": "board", "tab": "Week", "row_index": 2, "expert_label": "label"}
        run = {"id": 3, "settings": {"board": board_row}}

        with patch("main.get_run", return_value=(run, None)), \
                patch("main.resume_run") as plain, \
                patch("main.resume_board_run", return_value=({"run_id": 3}, None)) as board_resume:
            summary, error = resume_existing_run(None, None, None, None, 3, None, 1, None, "output")

        self.assertIsNone(error)
        self.assertEqual(summary, {"run_id": 3})
        plain.assert_not_called()
        board_resume.assert_called_once()


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestBoardResumeJoin(unittest.TestCase):
    """A board resume joined with what main does next: no second export, error becomes a failed run."""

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
            patch("enrichment.board_runner.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.get_pdf_text", side_effect=native_text),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def file_link(self, sheet_id: str) -> str:
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"

    def board_service(self, status: str) -> FakeService:
        rows = [list(BOARD_HEADERS), [LABEL, "Open file", status, "2026-11-20", "", ""]]
        links = {(BOARD_SHEET, BOARD_TAB, 1, 1): self.file_link("file-0")}
        return FakeService(
            {BOARD_SHEET: {BOARD_TAB: rows}, "file-0": {"Final": complaint_rows(3, "file-0")}},
            links,
        )

    def board_settings(self) -> dict:
        return {"sheet_id": BOARD_SHEET, "tab": BOARD_TAB, "row_index": 2, "expert_label": LABEL}

    def make_run(self, done: int, finished: bool) -> int:
        settings = {
            "lookup_enabled": False,
            "prompt_change": "stop",
            "workers": 1,
            "max_cost": None,
            "board": self.board_settings(),
        }
        run_id, error = create_run(self.pool, "file-0", "Final", "Output", EXPERT, settings)
        self.assertIsNone(error)
        rows = []
        for offset in range(3):
            rows.append({"row_index": 2 + offset,
                         "Complaint Link": f"https://example.com/file-0/{offset}.pdf"})
        added, error = add_jobs(self.pool, run_id, rows)
        self.assertIsNone(error)
        self.assertEqual(added, 3)
        for _ in range(done):
            job, claim_error = claim_job(self.pool, run_id)
            self.assertIsNone(claim_error)
            finished_job, finish_error = finish_job(
                self.pool, job["id"], [{"row_index": job["row_index"], "expert": EXPERT}], 0.01, None,
            )
            self.assertIsNone(finish_error)
            self.assertTrue(finished_job)
        status = "finished" if finished else "stopped"
        changed, error = finish_run(self.pool, run_id, status)
        self.assertIsNone(error)
        self.assertTrue(changed)
        return run_id

    def make_unboarded_run(self) -> int:
        settings = {"lookup_enabled": False, "prompt_change": "stop", "workers": 1, "max_cost": None}
        run_id, error = create_run(self.pool, "file-0", "Final", "Output", EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [{"row_index": 2, "Complaint Link": "https://example.com/a.pdf"}])
        finish_run(self.pool, run_id, "finished")
        return run_id

    def resume(self, service: FakeService, run_id: int, max_cost: float | None = None,
               openrouter: FakeOpenRouter | None = None) -> tuple[dict | None, str | None]:
        return resume_existing_run(
            self.pool, service, None, openrouter or FakeOpenRouter(), run_id, None, 1, max_cost,
            self.tmp_dir.name,
        )

    def board_cell(self, service: FakeService, row_number: int, column: int) -> str:
        rows = service.sheets[BOARD_SHEET][BOARD_TAB]
        if row_number - 1 >= len(rows):
            return ""
        row = rows[row_number - 1]
        if column >= len(row):
            return ""
        return row[column]

    def output_writes(self, service: FakeService) -> list:
        return [write for write in service.writes if "Output" in write["range"]]

    def test_stopped_board_resume_is_not_exported(self):
        service = self.board_service("IN PROGRESS")
        run_id = self.make_run(done=1, finished=False)

        summary, error = self.resume(service, run_id, max_cost=0.01)
        summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(self.output_writes(service), [])
        self.assertNotIn("Output", service.sheets["file-0"])
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "IN PROGRESS")

    def test_failed_board_resume_is_not_exported_and_is_an_error(self):
        service = self.board_service("IN PROGRESS")
        run_id = self.make_run(done=3, finished=True)

        with patch("enrichment.board_runner.export_run", return_value=(None, "export: boom")), \
                patch("main.export_run") as main_export:
            summary, error = self.resume(service, run_id)
            summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertEqual(summary["status"], "error")
        self.assertEqual(error, "export: boom")
        main_export.assert_not_called()
        self.assertEqual(self.output_writes(service), [])
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "ERROR")

    def test_finished_board_resume_is_exported_once(self):
        service = self.board_service("IN PROGRESS")
        run_id = self.make_run(done=3, finished=True)

        with patch("main.export_run") as main_export:
            summary, error = self.resume(service, run_id)
            summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        main_export.assert_not_called()
        self.assertEqual(len(self.output_writes(service)), 1)
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")

    def test_resume_of_a_finished_board_run_exports_and_marks_done(self):
        service = self.board_service("IN PROGRESS")
        run_id = self.make_run(done=3, finished=True)

        summary, error = self.resume(service, run_id)
        summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(service, 2, PROGRESS_COLUMN),
                         f"run {run_id}: 3 rows, $0.03")
        self.assertIn("gid=", self.board_cell(service, 2, OUTPUT_COLUMN))

    def test_resume_after_a_failed_export_turns_error_into_done(self):
        service = self.board_service("ERROR")
        run_id = self.make_run(done=3, finished=True)

        summary, error = self.resume(service, run_id)
        summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(service, 2, PROGRESS_COLUMN),
                         f"run {run_id}: 3 rows, $0.03")

    def test_resume_of_a_finished_board_run_makes_no_paid_call(self):
        service = self.board_service("IN PROGRESS")
        run_id = self.make_run(done=3, finished=True)
        openrouter = FakeOpenRouter()

        summary, error = self.resume(service, run_id, openrouter=openrouter)
        summary, error = finish_resumed_run(service, self.pool, summary, error)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(openrouter.calls, 0)

    def test_resume_of_a_finished_run_without_board_is_still_an_error(self):
        run_id = self.make_unboarded_run()

        summary, error = self.resume(self.board_service("NOT STARTED"), run_id)

        self.assertIsNone(summary)
        self.assertIn("finished", error)


class TestRowsOption(unittest.TestCase):
    BOARD_LINK = "https://docs.google.com/spreadsheets/d/board-sheet/edit"

    def test_rows_without_board_is_refused(self):
        argv = ["main.py", "--link", "https://docs.google.com/spreadsheets/d/one/edit",
                "--expert", EXPERT, "--rows", "2"]

        with patch("sys.argv", argv), self.assertRaises(SystemExit):
            parse_args()

    def test_bad_rows_text_is_refused_before_any_client_is_built(self):
        argv = ["main.py", "--board", self.BOARD_LINK, "--rows", "abc"]

        with patch("sys.argv", argv), \
                patch("main.get_db_pool") as pool, \
                patch("main.get_service") as service, \
                patch("main.run_board") as board, \
                self.assertRaises(SystemExit):
            run_main()

        pool.assert_not_called()
        service.assert_not_called()
        board.assert_not_called()

    def test_rows_reach_run_board(self):
        argv = ["main.py", "--board", self.BOARD_LINK, "--rows", "14,16"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.get_ocr_client", return_value=None), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.run_board", return_value=({"done": 0}, None)) as board:
            run_main()

        self.assertEqual(board.call_args.kwargs["rows_wanted"], [14, 16])


class TestRetryFailedOption(unittest.TestCase):

    BOARD_LINK = "https://docs.google.com/spreadsheets/d/board-sheet/edit"
    SHEET_LINK = "https://docs.google.com/spreadsheets/d/one/edit"

    def test_retry_failed_cannot_be_combined_with_board_link_resume_or_export(self):
        extra_args = [
            ["--board", self.BOARD_LINK],
            ["--link", self.SHEET_LINK],
            ["--resume", "3"],
            ["--export", "3"],
        ]
        for extra in extra_args:
            with self.subTest(extra=extra):
                argv = ["main.py", "--retry-failed", "5"] + extra
                with patch("sys.argv", argv), self.assertRaises(SystemExit):
                    parse_args()

    def test_retry_failed_ending_in_error_exits_1(self):
        argv = ["main.py", "--retry-failed", "5"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.get_ocr_client", return_value=None), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.retry_failed_run", return_value=(None, "retry: boom")), \
                self.assertRaises(SystemExit) as raised:
            run_main()

        self.assertEqual(raised.exception.code, 1)


class TestLocalOcrHealth(unittest.TestCase):

    SHEET_LINK = "https://docs.google.com/spreadsheets/d/one/edit"

    def test_main_with_local_backend_stops_before_any_run_when_health_fails(self):
        argv = ["main.py", "--link", self.SHEET_LINK, "--expert", EXPERT, "--max-cost", "5"]

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.get_ocr_client", return_value=object()), \
                patch("main.check_health",
                      return_value="local OCR service not reachable at http://127.0.0.1:8200"), \
                patch("main.get_db_pool") as pool, \
                patch("main.get_service") as service, \
                patch("main.run_pipeline") as pipeline, \
                self.assertLogs(level="ERROR") as captured, \
                self.assertRaises(SystemExit) as raised:
            run_main()

        self.assertEqual(raised.exception.code, 1)
        pool.assert_not_called()
        service.assert_not_called()
        pipeline.assert_not_called()
        message = captured.records[-1].getMessage()
        self.assertTrue(message.startswith("ocr:"), message)

    def test_dry_run_makes_no_health_check_with_the_local_backend(self):
        argv = ["main.py", "--link", self.SHEET_LINK, "--expert", EXPERT, "--dry-run"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.check_health") as health, \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.get_ocr_client", return_value=None), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.run_pipeline", return_value=({"dry_run": True}, None)):
            run_main()

        health.assert_not_called()

    def test_export_makes_no_health_check_with_the_local_backend(self):
        argv = ["main.py", "--export", "3"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.check_health") as health, \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.export_run", return_value=({"rows": 1}, None)) as export:
            run_main()

        health.assert_not_called()
        export.assert_called_once()


class TestOcrBackendReachesEveryRunPath(unittest.TestCase):

    SHEET_LINK = "https://docs.google.com/spreadsheets/d/one/edit"
    BOARD_LINK = "https://docs.google.com/spreadsheets/d/board-sheet/edit"

    def test_board_run_builds_the_configured_ocr_client(self):
        argv = ["main.py", "--board", self.BOARD_LINK]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.get_ocr_client", return_value="local-client") as client, \
                patch("main.check_health", return_value=None), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.run_board", return_value=({"done": 0}, None)):
            run_main()

        client.assert_called_with("local")

    def test_match_run_builds_the_configured_ocr_client(self):
        argv = ["main.py", "--match", "--link", self.SHEET_LINK, "--max-cost", "5"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.get_ocr_client", return_value="local-client") as client, \
                patch("main.check_health", return_value=None), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value="service"), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.run_match_pipeline", return_value=({"run_id": 7, "jobs_left": 0}, None)), \
                patch("main.export_run", return_value=({"rows": 1, "csv_path": "x", "tab": "Out"}, None)):
            run_main()

        client.assert_called_with("local")

    def test_link_run_builds_the_configured_ocr_client(self):
        argv = ["main.py", "--link", self.SHEET_LINK, "--expert", EXPERT]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.OCR_BACKEND", "local"), \
                patch("main.get_ocr_client", return_value="local-client") as client, \
                patch("main.check_health", return_value=None), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value="service"), \
                patch("main.get_openrouter_client", return_value=None), \
                patch("main.run_pipeline", return_value=({"run_id": 7, "jobs_left": 0}, None)), \
                patch("main.export_run", return_value=({"rows": 1, "csv_path": "x", "tab": "Out"}, None)):
            run_main()

        client.assert_called_with("local")


class TestMatchOption(unittest.TestCase):

    SHEET_LINK = "https://docs.google.com/spreadsheets/d/match-sheet/edit"
    BOARD_LINK = "https://docs.google.com/spreadsheets/d/board-sheet/edit"

    def parse(self, argv: list[str]) -> SimpleNamespace:
        with patch("sys.argv", ["main.py"] + argv):
            return parse_args()

    def test_match_needs_a_link(self):
        with self.assertRaises(SystemExit):
            self.parse(["--match"])

    def test_match_and_expert_do_not_go_together(self):
        self.assertEqual(self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5"]).match, True)
        extra_args = [
            ["--expert", EXPERT],
            ["--board", self.BOARD_LINK],
            ["--resume", "3"],
            ["--retry-failed", "3"],
            ["--export", "3"],
        ]
        for extra in extra_args:
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5"] + extra)

    def test_home_expert_only_goes_with_match(self):
        with self.assertRaises(SystemExit):
            self.parse(["--link", self.SHEET_LINK, "--expert", EXPERT, "--home-expert", EXPERT])
        args = self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5", "--home-expert", EXPERT])
        self.assertEqual(args.home_expert, EXPERT)
        self.assertIsNone(self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5"]).home_expert)

    def test_home_expert_reaches_the_match_run(self):
        argv = ["main.py", "--match", "--link", self.SHEET_LINK, "--max-cost", "2.5", "--home-expert", EXPERT]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value="service"), \
                patch("main.get_ocr_client", return_value="mistral"), \
                patch("main.get_openrouter_client", return_value="openrouter"), \
                patch("main.run_match_pipeline", return_value=({"run_id": 7, "jobs_left": 1}, None)) as match:
            run_main()

        self.assertEqual(match.call_args.kwargs["home_expert"], EXPERT)

    def test_screened_only_goes_with_match_and_without_a_home_expert(self):
        base = ["--link", self.SHEET_LINK, "--max-cost", "5", "--screened", "consumer_claims"]
        for argv in (base + ["--expert", EXPERT], base + ["--match", "--home-expert", EXPERT]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.parse(argv)
        self.assertEqual(self.parse(base + ["--match"]).screened, "consumer_claims")

    def test_screened_decision_is_priority_or_review_and_needs_screened(self):
        base = ["--link", self.SHEET_LINK, "--max-cost", "5", "--match"]
        screened = base + ["--screened", "consumer_claims"]
        self.assertEqual(self.parse(screened).screened_decision, "PRIORITY")
        self.assertEqual(self.parse(screened + ["--screened-decision", "REVIEW"]).screened_decision, "REVIEW")
        for argv in (screened + ["--screened-decision", "SKIP"], base + ["--screened-decision", "REVIEW"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.parse(argv)

    def test_screened_cases_needs_screened(self):
        base = ["--link", self.SHEET_LINK, "--max-cost", "5", "--match"]
        screened = base + ["--screened", "consumer_claims"]
        self.assertEqual(self.parse(screened).screened_cases, "covered")
        for choice in ("covered", "uncovered", "all"):
            self.assertEqual(self.parse(screened + ["--screened-cases", choice]).screened_cases, choice)
        for argv in (screened + ["--screened-cases", "some"], base + ["--screened-cases", "uncovered"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.parse(argv)

    def test_screened_reaches_the_match_run(self):
        argv = ["main.py", "--match", "--link", self.SHEET_LINK, "--dry-run", "--screened", "consumer_claims",
                "--screened-decision", "REVIEW", "--screened-cases", "uncovered"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value="service"), \
                patch("main.run_match_pipeline", return_value=({"dry_run": True}, None)) as match:
            run_main()

        self.assertEqual(match.call_args.kwargs["screened"], "consumer_claims")
        self.assertEqual(match.call_args.kwargs["screened_decision"], "REVIEW")
        self.assertEqual(match.call_args.kwargs["screened_cases"], "uncovered")

    def test_rows_is_not_a_match_option(self):
        with self.assertRaises(SystemExit):
            self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5", "--rows", "2"])

    def test_paid_match_run_needs_a_limit(self):
        with self.assertRaises(SystemExit):
            self.parse(["--match", "--link", self.SHEET_LINK])

        args = self.parse(["--match", "--link", self.SHEET_LINK, "--max-cost", "5"])
        self.assertEqual(args.max_cost, 5.0)
        dry = self.parse(["--match", "--link", self.SHEET_LINK, "--dry-run"])
        self.assertTrue(dry.dry_run)

    def test_every_option_reaches_the_match_run_and_it_is_exported(self):
        argv = ["main.py", "--match", "--link", self.SHEET_LINK, "--input-tab", "In", "--output-tab", "Out",
                "--start-row", "5", "--limit", "50", "--no-email-lookup", "--keep-old", "--max-cost", "2.5",
                "--workers", "4"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value="service"), \
                patch("main.get_ocr_client", return_value="mistral"), \
                patch("main.get_openrouter_client", return_value="openrouter"), \
                patch("main.run_match_pipeline", return_value=({"run_id": 7, "jobs_left": 0}, None)) as match, \
                patch("main.export_run", return_value=({"rows": 1, "csv_path": "x", "tab": "Out"}, None)) as export:
            run_main()

        self.assertEqual(match.call_args.args, (
            pool, "service", "mistral", "openrouter", self.SHEET_LINK, "In", "Out", 5, 50, False, "keep", False,
            2.5, 4,
        ))
        self.assertEqual(export.call_args.args[2], 7)

    def test_match_dry_run_builds_no_client(self):
        argv = ["main.py", "--match", "--link", self.SHEET_LINK, "--dry-run"]
        pool = SimpleNamespace(close=lambda: None)

        with patch("sys.argv", argv), \
                patch("main.get_db_pool", return_value=pool), \
                patch("main.get_service", return_value=object()), \
                patch("main.get_ocr_client") as mistral, \
                patch("main.get_openrouter_client") as openrouter, \
                patch("main.run_match_pipeline", return_value=({"dry_run": True}, None)) as match:
            run_main()

        mistral.assert_not_called()
        openrouter.assert_not_called()
        match.assert_called_once()
        self.assertEqual(match.call_args.args[4], self.SHEET_LINK)
        self.assertIs(match.call_args.args[11], True)
        self.assertIsNone(match.call_args.args[2])
        self.assertIsNone(match.call_args.args[3])
