import csv
import io
import os
import tempfile
import unittest
from unittest.mock import patch

from googleapiclient.errors import HttpError
from psycopg_pool import ConnectionPool

from enrichment import export as export_module
from enrichment.config import MATCH_RUN_EXPERT
from enrichment.db import apply_schema
from enrichment.export import (
    build_table,
    export_run,
    home_expert_rows,
    output_rows_from_jobs,
    save_csv,
    sheet_table_text,
    table_of_run,
    table_text,
    table_to_csv,
)
from enrichment.format_output import (
    MATCH_COLUMNS,
    SPEC_COLUMNS,
    build_output_rows,
    default_columns,
)
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_job, get_run
from enrichment.lookup_rules import DEFAULT_RULE

INPUT_ROW = {"row_index": 2, "Complaint Link": "https://x.com/a.pdf"}
PDF_OK = {"text": "body", "source": "native", "error": None}

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"
TEST_DB_POOL_SIZE = 4
LINK = "Complaint Link"
EXPERT = "expert"


class TestBuildTable(unittest.TestCase):

    def test_default_columns_match_what_build_output_rows_writes(self):
        extract = {
            "attorneys": [{"first_name": "A", "last_name": "B"}],
            "case_name_short": "Smith v Jones",
        }
        output_rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)

        self.assertEqual(list(output_rows[0]), default_columns())

    def test_header_puts_default_columns_first_whatever_the_key_order(self):
        shuffled = {}
        for column in reversed(default_columns()):
            shuffled[column] = ""

        header, _ = build_table([shuffled])

        self.assertEqual(header, default_columns())

    def test_header_always_has_every_default_column(self):
        failed_row = {"row_index": 2, "download_error": "download: 404"}

        header, _ = build_table([failed_row])

        self.assertEqual(header, default_columns())
        self.assertIn("case_name_short", header)
        self.assertIn("attorney_email", header)
        self.assertIn("email_check", header)

    def test_extra_columns_come_after_the_defaults_sorted_by_name(self):
        output_rows = [
            {"row_index": 2, "zebra_field": "z", "alpha_field": "a"},
            {"row_index": 3, "middle_field": "m", "alpha_field": "b"},
        ]

        header, _ = build_table(output_rows)

        self.assertEqual(header, default_columns() + ["alpha_field", "middle_field", "zebra_field"])

    def test_extra_columns_go_after_the_defaults(self):
        extract = {"attorneys": [], "case_name_short": "Smith v Jones"}
        first = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)
        extract_with_extra = {**extract, "expert_specific_score": "high"}
        second = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract_with_extra, None)

        header, rows = build_table(first + second)

        self.assertEqual(header, list(first[0]) + ["expert_specific_score"])
        self.assertEqual(header[:4], ["row_index", "expert", "complaint_cell_value", "pdf_url"])
        self.assertEqual(rows[1][header.index("expert_specific_score")], "high")

    def test_missing_values_become_empty_strings(self):
        output_rows = [
            {"row_index": 2, "expert": "ariel", "extra": "1"},
            {"row_index": 3},
        ]
        header, rows = build_table(output_rows)
        self.assertEqual(header, default_columns() + ["extra"])
        self.assertEqual(rows[0][header.index("extra")], "1")
        self.assertEqual(rows[1][header.index("extra")], "")
        self.assertEqual(rows[1][header.index("expert")], "")

    def test_booleans_none_and_lists_are_formatted_like_today(self):
        output_rows = [{
            "flag": True,
            "other_flag": False,
            "nothing": None,
            "items": ["a", "b"],
            "mapping": {"k": 1},
            "count": 4,
        }]
        header, rows = build_table(output_rows)
        row = rows[0]
        self.assertEqual(row[header.index("flag")], "TRUE")
        self.assertEqual(row[header.index("other_flag")], "FALSE")
        self.assertEqual(row[header.index("nothing")], "")
        self.assertEqual(row[header.index("items")], '["a", "b"]')
        self.assertEqual(row[header.index("mapping")], '{"k": 1}')
        self.assertEqual(row[header.index("count")], 4)

    def test_empty_output_gives_an_empty_table(self):
        header, rows = build_table([])
        self.assertEqual(header, [])
        self.assertEqual(rows, [])


class TestTableText(unittest.TestCase):

    def test_whole_number_float_reads_like_the_sheet_shows_it(self):
        header = ["row_index", "claim_amount", "confidence_score"]
        written = table_text(header, [[95, 400000.0, 1.0]])
        shown = sheet_table_text([header, ["95", "400000", "1"]])

        self.assertEqual(written, shown)

    def test_float_with_decimals_is_kept(self):
        self.assertEqual(table_text(["a"], [[0.95], [1250000.5]]), [["a"], ["0.95"], ["1250000.5"]])

    def test_text_that_looks_like_a_float_is_kept(self):
        self.assertEqual(table_text(["a"], [["400000.0"]]), [["a"], ["400000.0"]])

    def test_a_changed_number_is_still_a_change(self):
        self.assertNotEqual(table_text(["a"], [[1.0]]), sheet_table_text([["a"], ["2"]]))

    def test_infinite_number_does_not_crash(self):
        self.assertEqual(table_text(["a"], [[float("inf")]]), [["a"], ["inf"]])


class TestTableToCsv(unittest.TestCase):

    def test_csv_round_trips_commas_quotes_and_newlines(self):
        header = ["outreach_one_liner"]
        rows = [['I saw Smith v Jones, and "noted" it.\nThen wrote.']]

        text = table_to_csv(header, rows)
        parsed = list(csv.reader(io.StringIO(text)))

        self.assertEqual(parsed, [header] + rows)
        self.assertNotIn("\r", text)


class TestSaveCsv(unittest.TestCase):

    def test_save_csv_creates_the_folder_and_leaves_no_tmp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "export.csv")
            text = "a,b\n1,2\n"

            result, error = save_csv(path, text)

            self.assertIsNone(error)
            self.assertEqual(result, path)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), text)
            self.assertEqual(os.listdir(os.path.dirname(path)), ["export.csv"])


class FakeResponse:
    status = 400
    reason = "Bad Request"


def http_error() -> HttpError:
    return HttpError(FakeResponse(), b'{"error": {"message": "boom"}}')


class FakeRequest:

    def __init__(self, result: dict | None = None):
        self.result = result or {}

    def execute(self) -> dict:
        return self.result


class FakeValues:

    def __init__(self, calls: list, error: Exception | None):
        self.calls = calls
        self.error = error

    def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict) -> FakeRequest:
        if self.error:
            raise self.error
        self.calls.append({
            "range": range,
            "valueInputOption": valueInputOption,
            "values": body["values"],
        })
        return FakeRequest()


class FakeSpreadsheets:

    def __init__(self, calls: list, tabs: list, error: Exception | None):
        self.calls = calls
        self.tabs = tabs
        self.error = error

    def values(self) -> FakeValues:
        return FakeValues(self.calls, self.error)

    def get(self, spreadsheetId: str, fields: str) -> FakeRequest:
        sheets = []
        for index, title in enumerate(self.tabs):
            sheets.append({"properties": {"title": title, "sheetId": index}})
        return FakeRequest({"sheets": sheets})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> FakeRequest:
        title = body["requests"][0]["addSheet"]["properties"]["title"]
        self.tabs.append(title)
        return FakeRequest()


class FakeService:

    def __init__(self, tabs: list | None = None, error: Exception | None = None):
        self.calls = []
        self.tabs = list(tabs or [])
        self.error = error

    def spreadsheets(self) -> FakeSpreadsheets:
        return FakeSpreadsheets(self.calls, self.tabs, self.error)


def read_csv(path: str) -> list[list[str]]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.reader(f))


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestExportRun(unittest.TestCase):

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

    def tearDown(self):
        self.pool.close()

    def make_run(self, output_tab: str | None = "Results") -> int:
        run_id, error = create_run(self.pool, "sheet-id", "Input", output_tab, EXPERT, {})
        self.assertIsNone(error)
        return run_id

    def add_input_rows(self, run_id: int, row_indexes: list[int]) -> None:
        rows = []
        for row_index in row_indexes:
            rows.append({"row_index": row_index, LINK: f"https://example.com/{row_index}.pdf"})
        added, error = add_jobs(self.pool, run_id, rows)
        self.assertIsNone(error)
        self.assertEqual(added, len(rows))

    def finish_next_job(self, run_id: int, output_rows: list[dict] | None,
                        error: str | None = None) -> None:
        job, claim_error = claim_job(self.pool, run_id)
        self.assertIsNone(claim_error)
        self.assertIsNotNone(job)
        finished, finish_error = finish_job(self.pool, job["id"], output_rows, 0.0, error)
        self.assertIsNone(finish_error)
        self.assertTrue(finished)

    def test_export_run_writes_csv_then_tab_with_all_rows_in_row_order(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2, 3, 4])
        outputs = [
            [{"row_index": 2, "expert": EXPERT, "case_name_short": "A"}],
            [{"row_index": 3, "expert": EXPERT, "case_name_short": "B"}],
            [{"row_index": 4, "expert": EXPERT, "case_name_short": "C"}],
        ]
        for output_rows in outputs:
            self.finish_next_job(run_id, output_rows)

        order = []
        real_save_csv = export_module.save_csv
        real_write_table = export_module.write_table

        def recording_save_csv(path: str, text: str):
            order.append("csv")
            return real_save_csv(path, text)

        def recording_write_table(service, sheet_id, tab, header, rows):
            order.append("tab")
            return real_write_table(service, sheet_id, tab, header, rows)

        service = FakeService(tabs=["Results"])
        with patch("enrichment.export.save_csv", side_effect=recording_save_csv), \
                patch("enrichment.export.write_table", side_effect=recording_write_table):
            result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(order, ["csv", "tab"])
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["tab"], "Results")
        self.assertEqual(result["csv_path"], os.path.join(self.tmp_dir.name, f"run_{run_id}.csv"))
        self.assertGreater(result["cells"], 0)

        parsed = read_csv(result["csv_path"])
        header = parsed[0]
        row_index_column = header.index("row_index")
        self.assertEqual([row[row_index_column] for row in parsed[1:]], ["2", "3", "4"])
        self.assertEqual([row[header.index("case_name_short")] for row in parsed[1:]], ["A", "B", "C"])

        self.assertEqual(len(service.calls), 1)
        self.assertEqual(service.calls[0]["range"], "'Results'!A1")
        self.assertEqual(service.calls[0]["values"][0], header)
        self.assertEqual([row[row_index_column] for row in service.calls[0]["values"][1:]],
                         [2, 3, 4])

    def test_export_run_header_is_in_default_order_after_the_database_round_trip(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2])
        extract = {"attorneys": [{"first_name": "A", "last_name": "B"}], "case_name_short": "A v B"}
        output_rows = build_output_rows(EXPERT, {"row_index": 2, LINK: "https://example.com/2.pdf"},
                                        LINK, PDF_OK, extract, None)
        self.finish_next_job(run_id, output_rows)
        service = FakeService(tabs=["Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        parsed = read_csv(result["csv_path"])
        self.assertEqual(parsed[0], default_columns())

    def test_export_run_uses_the_tab_name_stored_on_the_run(self):
        run_id = self.make_run("Client Results")
        self.add_input_rows(run_id, [2])
        self.finish_next_job(run_id, [{"row_index": 2, "expert": EXPERT}])
        service = FakeService(tabs=["Client Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["tab"], "Client Results")
        self.assertEqual(service.calls[0]["range"], "'Client Results'!A1")

    def test_export_run_without_a_stored_tab_uses_output_run_and_the_id(self):
        run_id = self.make_run(output_tab=None)
        stored_run, stored_error = get_run(self.pool, run_id)
        self.assertIsNone(stored_error)
        self.assertIsNone(stored_run["output_tab"])
        self.add_input_rows(run_id, [2])
        self.finish_next_job(run_id, [{"row_index": 2, "expert": EXPERT}])
        service = FakeService(tabs=[])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["tab"], f"Output run {run_id}")
        self.assertEqual(result["csv_path"], os.path.join(self.tmp_dir.name, f"run_{run_id}.csv"))
        self.assertEqual(service.calls[0]["range"], f"'Output run {run_id}'!A1")

    def test_export_run_keeps_the_csv_when_the_sheet_write_fails(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2])
        self.finish_next_job(run_id, [{"row_index": 2, "expert": EXPERT, "case_name_short": "A"}])
        service = FakeService(tabs=["Results"], error=http_error())

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("export:"))
        csv_path = os.path.join(self.tmp_dir.name, f"run_{run_id}.csv")
        self.assertTrue(os.path.exists(csv_path))
        parsed = read_csv(csv_path)
        self.assertEqual(parsed[1][parsed[0].index("row_index")], "2")

    def test_export_of_unknown_run_is_an_export_error(self):
        result, error = export_run(FakeService(), self.pool, 999999, self.tmp_dir.name)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("export:"))

    def test_job_that_failed_in_a_worker_still_appears_as_one_error_row(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2])
        self.finish_next_job(run_id, None, error="worker: row failed")
        service = FakeService(tabs=["Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)
        parsed = read_csv(result["csv_path"])
        header = parsed[0]
        row = parsed[1]
        self.assertEqual(row[header.index("row_index")], "2")
        self.assertEqual(row[header.index("extract_error")], "worker: row failed")
        self.assertEqual(row[header.index("pdf_url")], "https://example.com/2.pdf")

    def test_export_is_unchanged_when_a_job_has_rows_and_an_error(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2])
        output_rows = [{"row_index": 2, "expert": EXPERT, "pdf_url": "https://example.com/2.pdf",
                        "download_error": "download: 404", "extract_error": ""}]
        self.finish_next_job(run_id, output_rows, error="download: 404")
        service = FakeService(tabs=["Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)
        parsed = read_csv(result["csv_path"])
        header = parsed[0]
        row = parsed[1]
        self.assertEqual(row[header.index("row_index")], "2")
        self.assertEqual(row[header.index("download_error")], "download: 404")
        self.assertEqual(row[header.index("extract_error")], "")

    def test_export_of_a_run_with_no_output_writes_an_empty_table(self):
        run_id = self.make_run()
        service = FakeService(tabs=["Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 0)
        self.assertEqual(result["cells"], 0)
        with open(result["csv_path"], encoding="utf-8") as f:
            self.assertEqual(f.read(), "")
        self.assertEqual(service.calls, [])

    def test_export_skips_a_job_that_was_never_processed(self):
        run_id = self.make_run()
        self.add_input_rows(run_id, [2, 3])
        self.finish_next_job(run_id, [{"row_index": 2, "expert": EXPERT}])
        service = FakeService(tabs=["Results"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)
        parsed = read_csv(result["csv_path"])
        row_index_column = parsed[0].index("row_index")
        self.assertEqual([row[row_index_column] for row in parsed[1:]], ["2"])


HOME = "home-expert"
OTHER = "other-expert"


def match_row(row_index: int, expert: str, fit: str = "", error: str = "", rank="",
              download_error: str = "") -> dict:
    return {
        "row_index": row_index, "expert": expert, "expert_fit": fit, "extract_error": error,
        "download_error": download_error,
        "match_rank": rank, "match_fit": "possible_fit", "match_percent": 61,
        "matched_experts": f"{OTHER} 61", "reader_summary": "a summary", "attorney_side": "plaintiff",
    }


class TestHomeExpertRows(unittest.TestCase):
    """A board file was searched for one expert, so its tab shows only that expert (user, 2026-12-13)."""

    def test_only_the_home_experts_rows_are_kept(self):
        rows = [match_row(2, OTHER, "possible_fit", rank=1), match_row(2, HOME, "possible_fit", rank="home"),
                match_row(3, HOME, "strong_fit", rank=2), match_row(3, OTHER, "strong_fit", rank=1)]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([(row["row_index"], row["expert"]) for row in kept], [(2, HOME), (3, HOME)])
        self.assertEqual([row["expert_fit"] for row in kept], ["possible_fit", "strong_fit"])

    def test_a_not_fit_row_of_the_home_expert_is_left_out(self):
        # User, 2026-12-13: a not fit stays in the database, never in the sheet
        rows = [match_row(2, HOME, "not_fit"), match_row(2, "", error="match: jev: no usable expert"),
                match_row(3, HOME, "possible_fit")]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([(row["row_index"], row["expert_fit"]) for row in kept], [(3, "possible_fit")])

    def test_an_expert_with_its_own_fit_field_keeps_its_fits(self):
        rule = {"field": "case_fit", "values": ["qualified", "requires_manual_review"]}
        rows = [{**match_row(2, HOME), "case_fit": "qualified"},
                {**match_row(3, HOME), "case_fit": "not_qualified"},
                {**match_row(4, HOME), "case_fit": "requires_manual_review"}]

        kept = home_expert_rows(rows, HOME, rule)

        self.assertEqual([row["row_index"] for row in kept], [2, 4])

    def test_an_expert_without_a_fit_label_keeps_every_row(self):
        rows = [match_row(2, HOME), match_row(3, HOME, "not_fit")]

        kept = home_expert_rows(rows, HOME, {"all_named": True})

        self.assertEqual([row["row_index"] for row in kept], [2, 3])

    def test_the_match_columns_are_left_out(self):
        kept = home_expert_rows([match_row(2, HOME, "strong_fit", rank=1)], HOME, DEFAULT_RULE)

        for column in MATCH_COLUMNS:
            self.assertNotIn(column, kept[0])
        self.assertEqual(kept[0]["expert_fit"], "strong_fit")

    def test_a_complaint_the_expert_could_not_be_asked_keeps_its_error_row(self):
        # Changed on purpose 2026-12-13: a link without a PDF is now left out, an unread scan is not
        rows = [match_row(2, "", download_error="ocr: local: read timed out"), match_row(3, HOME, "strong_fit")]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([(row["row_index"], row["expert"]) for row in kept], [(2, ""), (3, HOME)])
        self.assertEqual(kept[0]["download_error"], "ocr: local: read timed out")

    def test_a_link_without_a_pdf_is_left_out(self):
        # User, 2026-12-13: no PDF means nothing to extract or enrich
        rows = [match_row(2, "", download_error="strip: no %PDF marker found"),
                match_row(3, "", download_error="download: 404 Client Error"),
                match_row(4, HOME, "strong_fit")]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([row["row_index"] for row in kept], [4])

    def test_error_rows_of_a_complaint_the_expert_answered_are_left_out(self):
        rows = [match_row(2, "", error="match: jev: no usable expert"), match_row(2, HOME, "possible_fit")]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([row["expert"] for row in kept], [HOME])

    def test_a_failed_answer_of_the_home_expert_is_kept(self):
        rows = [match_row(2, HOME, error="validate: expert_fit is missing"), match_row(2, OTHER, "strong_fit")]

        kept = home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertEqual([(row["expert"], row["extract_error"]) for row in kept],
                         [(HOME, "validate: expert_fit is missing")])

    def test_a_complaint_with_only_other_experts_is_left_out(self):
        self.assertEqual(home_expert_rows([match_row(2, OTHER, "strong_fit")], HOME, DEFAULT_RULE), [])

    def test_the_input_rows_are_not_changed(self):
        rows = [match_row(2, HOME, "strong_fit")]

        home_expert_rows(rows, HOME, DEFAULT_RULE)

        self.assertIn("match_rank", rows[0])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestExportOfAMatchRun(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def finished_match_run(self, settings: dict) -> int:
        run_id, error = create_run(self.pool, "sheet-id", "Input", "Output", MATCH_RUN_EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [{"row_index": 2, LINK: "https://example.com/2.pdf"},
                                     {"row_index": 3, LINK: "https://example.com/3.pdf", "Case Name": "Ray v Lee"},
                                     {"row_index": 4, LINK: "https://example.com/4.pdf"},
                                     {"row_index": 5, LINK: "https://example.com/5.pdf"}])
        for output_rows in ([match_row(2, OTHER, "possible_fit", rank=1), match_row(2, HOME, "possible_fit", rank="home")],
                            [match_row(3, "", download_error="download: 404")],
                            [match_row(5, "", download_error="ocr: local: read timed out")],
                            [match_row(4, HOME, "not_fit", rank=1), match_row(4, OTHER, "strong_fit", rank=2)]):
            job, error = claim_job(self.pool, run_id)
            self.assertIsNone(error)
            finish_job(self.pool, job["id"], output_rows, 0.0, None)
        return run_id

    def test_a_run_with_a_home_expert_exports_only_that_expert(self):
        run_id = self.finished_match_run({"home_expert": HOME})
        service = FakeService(tabs=["Output"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 2)
        written = service.calls[0]["values"]
        header = written[0]
        self.assertEqual(header, default_columns())
        experts = [row[header.index("expert")] for row in written[1:]]
        self.assertEqual(experts, [HOME, ""])
        self.assertEqual([row[header.index("row_index")] for row in written[1:]], [2, 5])
        parsed = read_csv(result["csv_path"])
        self.assertEqual(parsed[0], header)
        self.assertEqual(len(parsed), 3)

    def test_a_run_without_a_home_expert_exports_every_expert(self):
        run_id = self.finished_match_run({})
        service = FakeService(tabs=["Output"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        # every expert of a run without a home expert, but never a link without a PDF
        self.assertEqual(result["rows"], 5)
        written = service.calls[0]["values"]
        self.assertIn("match_rank", written[0])
        self.assertNotIn(3, [row[written[0].index("row_index")] for row in written[1:]])

    def tabs_written(self, service: FakeService) -> dict:
        written = {}
        for call in service.calls:
            written.setdefault(call["range"].split("!")[0].strip("'"), []).extend(call["values"])
        return written

    def test_a_screened_run_puts_the_not_fits_in_a_tab_of_their_own(self):
        run_id = self.finished_match_run({"screened": "consumer_claims"})
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM expert_contacts")
            conn.execute("DELETE FROM hubspot_experts")
            conn.execute("INSERT INTO hubspot_experts (contact_id, first_name, last_name, job_title, referral_fee) "
                         "VALUES (1, 'Ann', 'Lee', 'T', 10)")
            conn.execute("INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, 1)", (HOME,))
        service = FakeService(tabs=["Output"])

        result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual((result["rows"], result["not_fit_rows"]), (3, 3))
        tabs = self.tabs_written(service)
        tab = f"Not a fit run {run_id}"
        self.assertEqual(set(tabs), {"Output", tab})
        self.assertEqual(result["not_fit_tab"], tab)
        moved = [dict(zip(tabs[tab][0], values, strict=True)) for values in tabs[tab][1:]]
        self.assertEqual([(item["row_index"], item["expert"]) for item in moved], [(3, ""), (5, ""), (4, "Ann Lee")])
        self.assertEqual(moved[2]["experts_who_fit"], f"{OTHER} (strong)")
        self.assertEqual(moved[0]["case_name"], "Ray v Lee")
        header, rows, error = table_of_run(self.pool, run_id)
        self.assertEqual(tabs["Output"], [header, *rows])
        self.assertEqual(len(read_csv(os.path.join(self.tmp_dir.name, f"run_{run_id}_not_fit.csv"))), 4)

    def test_an_earlier_not_fit_tab_is_never_written_over(self):
        run_id = self.finished_match_run({"screened": "consumer_claims"})
        tab = f"Not a fit run {run_id}"

        for taken, expected in (([tab], f"{tab} (2)"), ([tab, f"{tab} (2)"], f"{tab} (3)")):
            with self.subTest(taken=taken):
                result, error = export_run(FakeService(tabs=["Output", *taken]), self.pool, run_id, self.tmp_dir.name)

                self.assertIsNone(error)
                self.assertEqual(result["not_fit_tab"], expected)

    def test_other_match_runs_get_no_not_fit_tab(self):
        for settings in ({}, {"home_expert": HOME}):
            with self.subTest(settings=settings):
                run_id = self.finished_match_run(settings)
                service = FakeService(tabs=["Output"])

                result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

                self.assertIsNone(error)
                self.assertNotIn("not_fit_tab", result)
                self.assertEqual(set(self.tabs_written(service)), {"Output"})

    def test_the_table_a_retry_compares_with_is_the_filtered_one(self):
        run_id = self.finished_match_run({"home_expert": HOME})

        header, rows, error = table_of_run(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(header, default_columns())
        self.assertEqual(len(rows), 2)

    def test_the_home_experts_rule_comes_from_the_lookup_rules_file(self):
        run_id, error = create_run(self.pool, "sheet-id", "Input", "Output", MATCH_RUN_EXPERT,
                                   {"home_expert": HOME})
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [{"row_index": 2, LINK: "https://example.com/2.pdf"}])
        job, error = claim_job(self.pool, run_id)
        finish_job(self.pool, job["id"], [match_row(2, HOME, "not_fit")], 0.0, None)
        rules = {"default": DEFAULT_RULE, HOME: {"all_named": True}}

        with patch("enrichment.export.load_lookup_rules", return_value=(rules, None)):
            result, error = export_run(FakeService(tabs=["Output"]), self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)

    def test_an_unreadable_rules_file_stops_the_export(self):
        run_id = self.finished_match_run({"home_expert": HOME})
        service = FakeService(tabs=["Output"])

        with patch("enrichment.export.load_lookup_rules", return_value=(None, "lookup rules x: bad")):
            result, error = export_run(service, self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(result)
        self.assertIn("lookup rules", error)
        self.assertEqual(service.calls, [])

    def test_an_expert_run_keeps_its_rows_without_a_pdf(self):
        run_id, error = create_run(self.pool, "sheet-id", "Input", "Output", EXPERT, {})
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [{"row_index": 2, LINK: "https://example.com/2.pdf"}])
        job, error = claim_job(self.pool, run_id)
        finish_job(self.pool, job["id"], [{"row_index": 2, "expert": EXPERT,
                                           "download_error": "strip: no %PDF marker found"}], 0.0, None)

        result, error = export_run(FakeService(tabs=["Output"]), self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)

    def test_an_expert_run_with_a_home_setting_is_not_filtered(self):
        run_id, error = create_run(self.pool, "sheet-id", "Input", "Output", EXPERT, {"home_expert": HOME})
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [{"row_index": 2, LINK: "https://example.com/2.pdf"}])
        job, error = claim_job(self.pool, run_id)
        finish_job(self.pool, job["id"], [{"row_index": 2, "expert": EXPERT, "case_name_short": "A"}], 0.0, None)

        result, error = export_run(FakeService(tabs=["Output"]), self.pool, run_id, self.tmp_dir.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)


class TestMatchTable(unittest.TestCase):

    def test_match_columns_come_right_after_the_defaults(self):
        output_rows = [{
            "row_index": 2,
            "expert": "",
            "reader_summary": "a summary",
            "match_rank": 1,
            "match_percent": 92,
            "zebra_field": "z",
        }]

        header, rows = build_table(output_rows)

        self.assertEqual(header, default_columns() + [
            "match_rank", "match_percent", "reader_summary", "zebra_field",
        ])
        self.assertEqual(rows[0][header.index("match_rank")], 1)
        self.assertEqual(rows[0][header.index("match_percent")], 92)
        self.assertEqual(rows[0][header.index("reader_summary")], "a summary")

    def test_match_columns_keep_the_constant_order_whatever_the_row_order(self):
        first = {"match_fit": "strong_fit", "attorney_side": "plaintiff", "match_rank": 1}
        second = {"matched_experts": "expert 92"}

        header, _rows = build_table([first, second])

        self.assertEqual(header, default_columns() + [
            "match_rank", "match_fit", "matched_experts", "attorney_side",
        ])

    def test_the_spec_columns_stand_between_the_defaults_and_the_match_columns(self):
        header, rows = build_table([{"match_rank": 1, "expert_specialty_spec_no_article": "chemist", "a_field": 1,
                                     "expert_specialty_spec": "a chemist", "case_name_spec": "A v. B"}])

        self.assertEqual(header, default_columns() + list(SPEC_COLUMNS) + ["match_rank", "a_field"])
        self.assertEqual(rows[0][len(default_columns()):], ["A v. B", "a chemist", "chemist", 1, 1])

    def test_header_of_a_normal_run_is_unchanged(self):
        extract = {"attorneys": [{"first_name": "A", "last_name": "B"}], "case_name_short": "A v B"}
        output_rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)

        header, _rows = build_table(output_rows)

        self.assertEqual(header, default_columns())

    def test_crashed_match_job_has_no_expert(self):
        jobs = [{"output_rows": None, "input_row": INPUT_ROW, "error": "worker: row failed"}]

        output_rows = output_rows_from_jobs(MATCH_RUN_EXPERT, jobs)

        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["expert"], "")
        self.assertEqual(output_rows[0]["extract_error"], "worker: row failed")

    def test_crashed_normal_job_keeps_its_expert(self):
        jobs = [{"output_rows": None, "input_row": INPUT_ROW, "error": "worker: row failed"}]

        output_rows = output_rows_from_jobs(EXPERT, jobs)

        self.assertEqual(output_rows[0]["expert"], EXPERT)

    def test_match_columns_constant_names_every_column_the_match_rows_write(self):
        self.assertEqual(MATCH_COLUMNS, (
            "match_rank", "match_fit", "match_percent", "matched_experts",
            "reader_summary", "attorney_side",
        ))
