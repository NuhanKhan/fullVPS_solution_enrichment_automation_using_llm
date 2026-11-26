import os
import tempfile
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.claims_filter import load_claims_filter
from enrichment.config import (
    ESTIMATED_COST_PER_ROW,
    ESTIMATED_LLM_COST_PER_ROW,
    MISTRAL_OCR_COST_PER_PAGE,
)
from enrichment.db import apply_schema
from enrichment.export import export_run
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_run
from enrichment.pipeline import prepare_sheet, resume_run, run_pipeline
from enrichment.store import save_extract
from main import main, parse_args
from tests.test_board_runner import PROMPTS, FakeOpenRouter, FakeService
from tests.test_pdf_text import REAL_PAGE

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 4
DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

SHEET = "file-0"
INPUT_TAB = "Final"
DONE_TAB = "Old results"
LINK = "Complaint Link"
EXPERT = "sameer_somal_defamation_valuations"
COST_PER_CALL = 0.01
OCR_PAGES = 3

SCAN_BYTES = b"%PDF-1.7 SCAN"
NATIVE_BYTES = b"%PDF-1.7 NATIVE"

INPUT_HEADERS = ["Complaint Link", "Claims", "Summary", "Case"]
DONE_HEADERS = ["complaint_cell_value", "download_error", "extract_error", "expert_fit"]


def url(name: str) -> str:
    return f"https://example.com/{name}.pdf"


def input_rows() -> list[list[str]]:
    return [
        list(INPUT_HEADERS),
        [url("done-native"), "Contract Claims", "", "done native"],
        [url("done-scan"), "Contract Claims", "", "done scan"],
        [url("read-native"), "Contract Claims", "defamation", "read native"],
        [url("read-scan"), "Contract Claims", "libel", "read scan"],
        [url("native-native"), "Contract Claims", "", "native only native"],
        [url("native-scan"), "Contract Claims", "", "native only scan"],
        [url("left-native"), "Lemon Law Claims", "", "left out native"],
        [url("left-scan"), "Product Liability Claims", "", "left out scan"],
    ]


def done_rows(links: list[str]) -> list[list[str]]:
    rows = [list(DONE_HEADERS)]
    for link in links:
        rows.append([link, "", "", "not_fit"])
    return rows


def save_answer(pool, link: str, prompt_version: str) -> None:
    saved, error = save_extract(pool, {
        "url": link,
        "expert": EXPERT,
        "prompt_version": prompt_version,
        "source": "native",
        "cost": COST_PER_CALL,
        "email_lookup": False,
        "extract": {"attorneys": [], "expert_fit": "not_fit"},
    })
    if error or not saved:
        raise AssertionError(error or "not saved")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class RunOptionsBase(unittest.TestCase):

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
        self.ocr_calls = []

        patchers = [
            patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.get_service_account_email",
                  return_value=("service@example.com", None)),
            patch("enrichment.pdf_text.download_pdf", side_effect=self.download_pdf),
            patch("enrichment.pdf_text.read_native_text", side_effect=self.read_native_text),
            patch("enrichment.pdf_text.ocr_pdf", side_effect=self.ocr_pdf),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def link(self) -> str:
        return f"https://docs.google.com/spreadsheets/d/{SHEET}/edit"

    def download_pdf(self, link: str) -> tuple[bytes | None, str | None]:
        if "-scan" in link:
            return (SCAN_BYTES, None)
        return (NATIVE_BYTES, None)

    def read_native_text(self, pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
        if pdf_bytes == SCAN_BYTES:
            return ("a court stamp", OCR_PAGES, None, 0, 0)
        return (REAL_PAGE, 1, None, 0, 0)

    def ocr_pdf(self, client, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
        self.ocr_calls.append(pdf_bytes)
        return ("scan text", OCR_PAGES, None)

    def run_expert(self, service, openrouter: FakeOpenRouter | None = None,
            skip_done_tabs: list[str] | None = None, claims_filter: bool = False,
            dry_run: bool = False, start_row: int = 2, limit: int | None = None,
            prompt_change: str = "stop") -> tuple[dict | None, str | None]:
        return run_pipeline(
            self.pool, service, None, openrouter or FakeOpenRouter(), self.link(), EXPERT,
            INPUT_TAB, None, start_row, limit, False, prompt_change, dry_run, None, 1,
            skip_done_tabs=skip_done_tabs, claims_filter=claims_filter,
        )

    def count_runs(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM runs").fetchone()[0]

    def jobs(self, run_id: int | None = None) -> list[dict]:
        with self.pool.connection() as conn:
            if run_id is None:
                rows = conn.execute(
                    "SELECT row_index, no_ocr, input_row FROM jobs ORDER BY row_index"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT row_index, no_ocr, input_row FROM jobs WHERE run_id = %s ORDER BY row_index",
                    (run_id,),
                ).fetchall()
        return [{"row_index": row[0], "no_ocr": row[1], "input_row": row[2]} for row in rows]


class TestPrepareSheetOrder(unittest.TestCase):

    def setUp(self):
        self.service = FakeService({SHEET: {
            INPUT_TAB: input_rows(),
            DONE_TAB: done_rows([url("done-native"), url("done-scan")]),
        }})
        self.claims_filter, self.error = load_claims_filter(EXPERT)
        if self.error:
            raise RuntimeError(self.error)

    def prepare(self, start_row: int = 2, limit: int | None = None):
        return prepare_sheet(
            self.service, f"https://docs.google.com/spreadsheets/d/{SHEET}/edit", INPUT_TAB, None,
            start_row, limit, done_tabs=[DONE_TAB], fit_field="expert_fit",
            claims_filter=self.claims_filter,
        )

    def test_the_limit_counts_after_done_rows_and_claims_are_left_out(self):
        prepared, error = self.prepare(limit=1)

        self.assertIsNone(error)
        self.assertEqual([row["row_index"] for row in prepared["selected"]], [4])

    def test_start_row_and_limit_together(self):
        prepared, error = self.prepare(start_row=5, limit=1)

        self.assertIsNone(error)
        self.assertEqual([row["row_index"] for row in prepared["selected"]], [5])

    def test_the_counts_describe_the_tab_before_start_row_and_limit(self):
        prepared, error = self.prepare(start_row=2, limit=1)

        self.assertIsNone(error)
        self.assertEqual(prepared["links_total"], 8)
        self.assertEqual(prepared["already_done"], 2)
        self.assertEqual(prepared["to_read"], 2)
        self.assertEqual(prepared["native_only"], 2)
        self.assertEqual(prepared["left_out_by_claims"], 2)

    def test_a_done_row_with_a_blank_fit_is_not_done(self):
        service = FakeService({SHEET: {
            INPUT_TAB: input_rows(),
            DONE_TAB: [list(DONE_HEADERS), [url("done-native"), "", "", ""]],
        }})

        prepared, error = prepare_sheet(
            service, f"https://docs.google.com/spreadsheets/d/{SHEET}/edit", INPUT_TAB, None,
            2, None, done_tabs=[DONE_TAB], fit_field="expert_fit",
            claims_filter=self.claims_filter,
        )

        self.assertIsNone(error)
        self.assertEqual(prepared["already_done"], 0)
        self.assertIn(2, [row["row_index"] for row in prepared["selected"]])

    def test_each_lane_has_its_own_count_and_links_are_compared_without_spaces(self):
        service = FakeService({SHEET: {
            INPUT_TAB: [
                list(INPUT_HEADERS),
                [" " + url("done-native") + " ", "Contract Claims", "", "done, with spaces"],
                ["no link", "Contract Claims", "defamation", "not a link"],
                [url("a"), "Contract Claims", "libel", ""],
                [url("b"), "Contract Claims", "slander", ""],
                [url("c"), "", "", ""],
                [url("d"), "Contract Claims", "", ""],
                [url("e"), "Lemon Law Claims", "", ""],
                [url("f"), "Lemon Law Claims", "", ""],
            ],
            DONE_TAB: done_rows([url("done-native"), "no link"]),
        }})

        prepared, error = prepare_sheet(
            service, f"https://docs.google.com/spreadsheets/d/{SHEET}/edit", INPUT_TAB, None,
            2, None, done_tabs=[DONE_TAB], fit_field="expert_fit", claims_filter=self.claims_filter,
        )

        self.assertIsNone(error)
        self.assertEqual(prepared["links_total"], 7)
        self.assertEqual(prepared["already_done"], 1)
        self.assertEqual(prepared["to_read"], 3)
        self.assertEqual(prepared["native_only"], 1)
        self.assertEqual(prepared["left_out_by_claims"], 2)

    def test_leave_out_rows_are_not_selected(self):
        prepared, error = self.prepare()

        self.assertIsNone(error)
        self.assertEqual([row["row_index"] for row in prepared["selected"]], [4, 5, 6, 7])

    def test_only_the_native_only_rows_are_marked_for_no_ocr(self):
        prepared, error = self.prepare()

        self.assertIsNone(error)
        self.assertEqual(prepared["no_ocr_rows"], {6, 7})


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunOptions(RunOptionsBase):

    def service(self, rows: list[list[str]] | None = None,
                done: list[list[str]] | None = None) -> FakeService:
        tabs = {INPUT_TAB: rows if rows is not None else input_rows()}
        if done is not None:
            tabs[DONE_TAB] = done
        return FakeService({SHEET: tabs})

    def test_the_dry_run_reports_the_numbers_and_writes_nothing(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True,
                                      dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["already_done"], 2)
        self.assertEqual(summary["to_read"], 2)
        self.assertEqual(summary["native_only"], 2)
        self.assertEqual(summary["left_out_by_claims"], 2)
        self.assertEqual(summary["new"], 4)
        self.assertEqual(self.count_runs(), 0)
        self.assertEqual(service.writes, [])
        output = "\n".join(captured.output)
        self.assertIn("8 rows in the tab with a link", output)
        self.assertIn("2 already done in Old results", output)
        self.assertIn("2 to read, 2 native text only, 2 left out by claims", output)

    def test_the_estimate_prices_a_native_only_row_by_the_llm_alone(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True,
                                  dry_run=True)

        self.assertIsNone(error)
        expected = 2 * ESTIMATED_COST_PER_ROW + 2 * ESTIMATED_LLM_COST_PER_ROW
        self.assertAlmostEqual(summary["estimated_cost_usd"], round(expected, 4))

    def test_the_estimate_mixes_cached_changed_and_new_rows_of_both_lanes(self):
        save_answer(self.pool, url("read-native"), PROMPTS["expert_version"])
        save_answer(self.pool, url("read-scan"), "an-older-prompt")
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True,
                                  dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["cached"], 1)
        self.assertEqual(summary["prompt changed"], 1)
        self.assertEqual(summary["new"], 2)
        expected = ESTIMATED_COST_PER_ROW + 2 * ESTIMATED_LLM_COST_PER_ROW
        self.assertAlmostEqual(summary["estimated_cost_usd"], round(expected, 4))

    def test_a_real_run_stores_the_numbers_and_the_two_options(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 4)
        with self.pool.connection() as conn:
            settings = conn.execute("SELECT settings FROM runs WHERE id = %s",
                                    (summary["run_id"],)).fetchone()[0]
        self.assertEqual(settings["skip_done_tabs"], [DONE_TAB])
        self.assertIs(settings["claims_filter"], True)
        self.assertEqual(settings["already_done"], 2)
        self.assertEqual(settings["to_read"], 2)
        self.assertEqual(settings["native_only"], 2)
        self.assertEqual(settings["left_out_by_claims"], 2)

    def test_a_real_run_queues_only_the_two_lanes_and_marks_the_native_only_rows(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        _summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True)

        self.assertIsNone(error)
        self.assertEqual([job["row_index"] for job in self.jobs()], [4, 5, 6, 7])
        self.assertEqual({job["row_index"] for job in self.jobs() if job["no_ocr"]}, {6, 7})

    def test_a_real_run_keeps_the_input_row_exactly_as_the_sheet_row(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True)

        by_row = {job["row_index"]: job for job in self.jobs()}
        self.assertEqual(by_row[7]["input_row"], {
            "row_index": 7,
            LINK: url("native-scan"),
            "Claims": "Contract Claims",
            "Summary": "",
            "Case": "native only scan",
        })
        self.assertNotIn("no_ocr", by_row[7]["input_row"])

    def test_a_mixed_run_pays_ocr_for_the_read_scan_and_not_for_the_native_only_scan(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert(service, openrouter, skip_done_tabs=[DONE_TAB], claims_filter=True)

        self.assertIsNone(error)
        self.assertEqual(len(self.ocr_calls), 1)
        self.assertEqual(openrouter.calls, 3)
        expected = 3 * COST_PER_CALL + OCR_PAGES * MISTRAL_OCR_COST_PER_PAGE
        self.assertAlmostEqual(summary["cost_usd"], round(expected, 4))
        self.assertEqual(summary["failed"], 1)

    def test_the_second_run_with_the_first_table_as_done_tab_pays_only_for_what_is_left(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))
        first, error = self.run_expert(service, skip_done_tabs=[DONE_TAB], claims_filter=True)
        self.assertIsNone(error)
        exported, error = export_run(service, self.pool, first["run_id"], self.tmp_dir.name)
        self.assertIsNone(error)
        done_tab = exported["tab"]

        self.ocr_calls.clear()
        openrouter = FakeOpenRouter()
        second, error = self.run_expert(service, openrouter, skip_done_tabs=[done_tab, DONE_TAB])

        self.assertIsNone(error)
        second_jobs = self.jobs(second["run_id"])
        self.assertEqual([job["row_index"] for job in second_jobs], [7, 8, 9])
        self.assertEqual({job["no_ocr"] for job in second_jobs}, {False})
        self.assertEqual(len(self.ocr_calls), 2)
        self.assertEqual(openrouter.calls, 3)
        expected = 3 * COST_PER_CALL + 2 * OCR_PAGES * MISTRAL_OCR_COST_PER_PAGE
        self.assertAlmostEqual(second["cost_usd"], round(expected, 4))
        self.assertEqual(second["failed"], 0)

    def test_a_run_with_nothing_left_to_do_stops_before_a_run_is_created(self):
        rows = [
            list(INPUT_HEADERS),
            [url("done-native"), "Contract Claims", "", "done native"],
        ]
        service = self.service(rows=rows, done=done_rows([url("done-native")]))

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB])

        self.assertIsNone(error)
        self.assertIsNone(summary.get("run_id"))
        self.assertEqual(summary, {"rows": 0, "nothing_to_do": True, "already_done": 1})
        self.assertEqual(self.count_runs(), 0)
        self.assertIn("nothing left to do", "\n".join(captured.output))

    def test_a_run_with_every_claim_left_out_stops_before_a_run_is_created(self):
        rows = [
            list(INPUT_HEADERS),
            [url("left-native"), "Lemon Law Claims", "", "left out"],
        ]
        service = self.service(rows=rows)

        summary, error = self.run_expert(service, claims_filter=True)

        self.assertIsNone(error)
        self.assertEqual(summary, {"rows": 0, "nothing_to_do": True, "to_read": 0, "native_only": 0,
                                   "left_out_by_claims": 1})
        self.assertEqual(self.count_runs(), 0)

    def test_a_run_reads_a_complaint_again_whose_done_row_has_no_fit_label(self):
        rows = [list(INPUT_HEADERS), [url("done-native"), "Contract Claims", "", "done native"]]
        done = [list(DONE_HEADERS), [url("done-native"), "", "", ""]]
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert(self.service(rows=rows, done=done), openrouter,
                                         skip_done_tabs=[DONE_TAB])

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(openrouter.calls, 1)

    def test_a_bad_done_tab_stops_before_anything_is_paid_for_or_created(self):
        cases = {
            "no link column": ({DONE_TAB: [["row_index", "download_error"], [2, ""]]}, [DONE_TAB]),
            "empty": ({DONE_TAB: []}, [DONE_TAB]),
            "header only": ({DONE_TAB: [list(DONE_HEADERS)]}, [DONE_TAB]),
            "unknown": ({}, ["No such tab"]),
            "input tab": ({}, [INPUT_TAB]),
        }
        for name, (tabs, done) in cases.items():
            with self.subTest(name=name):
                service = FakeService({SHEET: {INPUT_TAB: [
                    list(INPUT_HEADERS),
                    [url("read-native"), "Contract Claims", "defamation", "read native"],
                ], **tabs}})
                openrouter = FakeOpenRouter()

                summary, error = self.run_expert(service, openrouter, skip_done_tabs=done)

                self.assertIsNone(summary)
                self.assertIsNotNone(error)
                self.assertEqual(openrouter.calls, 0)
                self.assertEqual(self.count_runs(), 0)

    def test_a_tab_without_the_claims_column_stops_before_a_run_is_created(self):
        service = self.service(rows=[
            [LINK, "Summary"],
            [url("read-native"), "defamation"],
        ])
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert(service, openrouter, claims_filter=True)

        self.assertIsNone(summary)
        self.assertIn("Claims", error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.count_runs(), 0)

    def test_an_expert_without_a_claims_filter_stops_before_a_run_is_created(self):
        service = self.service()
        openrouter = FakeOpenRouter()

        summary, error = run_pipeline(
            self.pool, service, None, openrouter, self.link(), "al_vangura_motor_vehicle",
            INPUT_TAB, None, 2, None, False, "stop", False, None, 1,
            claims_filter=True,
        )

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("claims: "), error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.count_runs(), 0)

    def test_a_resumed_run_keeps_no_ocr_on_a_crashed_job(self):
        run_id, error = create_run(self.pool, SHEET, INPUT_TAB, None, EXPERT,
                                   {"lookup_enabled": False, "prompt_change": "stop"})
        self.assertIsNone(error)
        added, error = add_jobs(
            self.pool, run_id,
            [{"row_index": 2, LINK: url("native-scan"), "Claims": "Contract Claims"}],
            no_ocr_rows={2},
        )
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        claimed, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        finish_run(self.pool, run_id, "stopped")

        summary, error = resume_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(self.ocr_calls, [])
        with self.pool.connection() as conn:
            output_rows = conn.execute(
                "SELECT output_rows FROM jobs WHERE run_id = %s AND row_index = 2", (run_id,)
            ).fetchone()[0]
        self.assertEqual(output_rows[0]["download_error"], "ocr: scan not read (--claims-filter)")
        self.assertEqual(claimed["row_index"], 2)

    def test_a_resume_logs_the_new_run_settings_in_one_line(self):
        settings = {
            "lookup_enabled": False, "prompt_change": "stop", "workers": 1, "max_cost": None,
            "skip_done_tabs": [DONE_TAB], "claims_filter": True,
            "already_done": 3, "to_read": 4, "native_only": 5, "left_out_by_claims": 6,
        }
        run_id, error = create_run(self.pool, SHEET, INPUT_TAB, None, EXPERT, settings)
        self.assertIsNone(error)

        with patch("enrichment.pipeline.runner.run_workers",
                   return_value=({"run_id": run_id, "jobs_left": 0}, None)), \
                self.assertLogs(level="INFO") as captured:
            _summary, error = resume_run(self.pool, None, None, run_id, None, 1, None)

        self.assertIsNone(error)
        line = next(line for line in captured.output if "claims filter" in line)
        self.assertIn(f"3 already done in {DONE_TAB}; claims filter on, 4 to read, 5 native text only, "
                      "6 left out by claims", line)

    def test_without_the_two_options_every_linked_row_is_a_job_without_no_ocr(self):
        rows = [
            list(INPUT_HEADERS),
            [url("plain-native"), "Contract Claims", "", "one"],
            [url("plain-scan"), "Contract Claims", "", "two"],
        ]
        service = self.service(rows=rows)
        openrouter = FakeOpenRouter()

        summary, error = self.run_expert(service, openrouter)

        self.assertIsNone(error)
        self.assertEqual([job["row_index"] for job in self.jobs()], [2, 3])
        self.assertEqual({job["no_ocr"] for job in self.jobs()}, {False})
        self.assertEqual(openrouter.calls, 2)
        self.assertEqual(len(self.ocr_calls), 1)
        with self.pool.connection() as conn:
            settings = conn.execute("SELECT settings FROM runs WHERE id = %s",
                                    (summary["run_id"],)).fetchone()[0]
        self.assertEqual(sorted(settings), ["lookup_enabled", "max_cost", "prompt_change", "workers"])

    def test_without_the_two_options_a_run_and_its_resume_log_nothing_about_them(self):
        rows = [list(INPUT_HEADERS), [url("plain-native"), "Contract Claims", "", "one"]]

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_expert(self.service(rows=rows))
            self.assertIsNone(error)
            with patch("enrichment.pipeline.runner.run_workers",
                       return_value=({"run_id": summary["run_id"], "jobs_left": 0}, None)):
                with self.pool.connection() as conn:
                    conn.execute("UPDATE runs SET status = 'stopped'")
                _summary, error = resume_run(self.pool, None, None, summary["run_id"], None, 1, None)
        self.assertIsNone(error)
        output = "\n".join(captured.output)
        for words in ("rows in the tab with a link", "already done", "claims"):
            self.assertNotIn(words, output)

    def test_without_the_two_options_a_tab_without_rows_still_makes_an_empty_run(self):
        summary, error = self.run_expert(self.service(rows=[list(INPUT_HEADERS)]))

        self.assertIsNone(error)
        self.assertNotIn("nothing_to_do", summary)
        self.assertEqual(self.count_runs(), 1)

    def test_the_output_tab_may_not_be_a_done_tab(self):
        service = self.service(done=done_rows([url("done-native")]))
        openrouter = FakeOpenRouter()

        summary, error = run_pipeline(
            self.pool, service, None, openrouter, self.link(), EXPERT, INPUT_TAB, DONE_TAB, 2, None,
            False, "stop", False, None, 1, skip_done_tabs=[DONE_TAB],
        )

        self.assertIsNone(summary)
        self.assertIn("overwrite", error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.count_runs(), 0)
        self.assertEqual(service.writes, [])

    def test_with_one_option_only_its_own_numbers_are_stored(self):
        service = self.service(done=done_rows([url("done-native"), url("done-scan")]))

        summary, error = self.run_expert(service, skip_done_tabs=[DONE_TAB])

        self.assertIsNone(error)
        with self.pool.connection() as conn:
            settings = conn.execute("SELECT settings FROM runs WHERE id = %s",
                                    (summary["run_id"],)).fetchone()[0]
        self.assertEqual(settings["skip_done_tabs"], [DONE_TAB])
        self.assertEqual(settings["already_done"], 2)
        for key in ("claims_filter", "to_read", "native_only", "left_out_by_claims"):
            self.assertNotIn(key, settings)

    def test_main_passes_both_options_to_the_run(self):
        calls = []

        def fake_run_pipeline(*args, **kwargs):
            calls.append(kwargs)
            return ({"dry_run": True}, None)

        argv = ["main.py", "--link", self.link(), "--expert", EXPERT, "--skip-done-tab", "A",
                "--skip-done-tab", "B", "--claims-filter", "--dry-run"]
        with patch("sys.argv", argv), patch("main.get_db_pool"), patch("main.get_service"), \
                patch("main.get_mistral_client"), patch("main.get_openrouter_client"), \
                patch("main.run_pipeline", side_effect=fake_run_pipeline):
            main()

        self.assertEqual(calls, [{"skip_done_tabs": ["A", "B"], "claims_filter": True}])


class TestNewRunOptionArgs(unittest.TestCase):

    SHEET_LINK = "https://docs.google.com/spreadsheets/d/one/edit"
    BOARD_LINK = "https://docs.google.com/spreadsheets/d/board/edit"

    def parse(self, argv: list[str]):
        with patch("sys.argv", ["main.py"] + argv):
            return parse_args()

    def test_both_options_are_off_by_default(self):
        args = self.parse(["--link", self.SHEET_LINK, "--expert", EXPERT])

        self.assertIsNone(args.skip_done_tabs)
        self.assertFalse(args.claims_filter)

    def test_skip_done_tab_may_be_given_more_than_once(self):
        args = self.parse(["--link", self.SHEET_LINK, "--expert", EXPERT,
                           "--skip-done-tab", "Old", "--skip-done-tab", "Older"])

        self.assertEqual(args.skip_done_tabs, ["Old", "Older"])

    def test_the_options_are_refused_with_every_other_mode(self):
        modes = [
            ["--board", self.BOARD_LINK],
            ["--match", "--link", self.SHEET_LINK, "--max-cost", "5"],
            ["--resume", "3"],
            ["--retry-failed", "3"],
            ["--export", "3"],
        ]
        for option in (["--skip-done-tab", "Old"], ["--claims-filter"]):
            for mode in modes:
                with self.subTest(option=option, mode=mode), self.assertRaises(SystemExit):
                    self.parse(option + mode)


if __name__ == "__main__":
    unittest.main()
