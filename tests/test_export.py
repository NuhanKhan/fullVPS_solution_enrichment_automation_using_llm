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
    output_rows_from_jobs,
    save_csv,
    sheet_table_text,
    table_text,
    table_to_csv,
)
from enrichment.format_output import MATCH_COLUMNS, build_output_rows, default_columns
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_job, get_run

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
    status = 500
    reason = "Server Error"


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
