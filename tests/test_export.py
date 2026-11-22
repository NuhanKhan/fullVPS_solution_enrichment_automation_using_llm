import csv
import io
import os
import tempfile
import unittest

from enrichment.export import build_table, save_csv, table_to_csv
from enrichment.format_output import build_output_rows

INPUT_ROW = {"row_index": 2, "Complaint Link": "https://x.com/a.pdf"}
PDF_OK = {"text": "body", "source": "native", "error": None}


class TestBuildTable(unittest.TestCase):

    def test_header_is_every_key_in_first_seen_order(self):
        output_rows = [
            {"row_index": 2, "expert": "ariel"},
            {"expert": "ariel", "case_name_short": "Smith v Jones"},
        ]
        header, _ = build_table(output_rows)
        self.assertEqual(header, ["row_index", "expert", "case_name_short"])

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
            {"a": "1", "b": "2"},
            {"a": "3"},
        ]
        header, rows = build_table(output_rows)
        self.assertEqual(header, ["a", "b"])
        self.assertEqual(rows, [["1", "2"], ["3", ""]])

    def test_booleans_none_and_lists_are_formatted_like_today(self):
        output_rows = [{
            "flag": True,
            "other_flag": False,
            "nothing": None,
            "items": ["a", "b"],
            "mapping": {"k": 1},
            "count": 4,
        }]
        _, rows = build_table(output_rows)
        self.assertEqual(
            rows[0],
            ["TRUE", "FALSE", "", '["a", "b"]', '{"k": 1}', 4],
        )

    def test_empty_output_gives_an_empty_table(self):
        header, rows = build_table([])
        self.assertEqual(header, [])
        self.assertEqual(rows, [])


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
