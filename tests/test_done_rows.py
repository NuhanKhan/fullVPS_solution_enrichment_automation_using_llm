import unittest
from unittest.mock import patch

from enrichment.done_rows import LINK_COLUMN, done_links, read_done_links
from tests.test_board_runner import FakeService

SHEET = "file-0"
INPUT_TAB = "Input"
DONE_TAB = "Old results"
SECOND_DONE_TAB = "Older results"

OURS = ["row_index", "expert", "complaint_cell_value", "download_error", "extract_error", "expert_fit"]
OLDER = ["complaint_cell_value", "download_error", "fit_label"]

LINK_A = "https://example.com/a.pdf"
LINK_B = "https://example.com/b.pdf"
LINK_C = "https://example.com/c.pdf"


def row(**values) -> list:
    """One result row in the order of OURS, with blanks for every column not given."""

    return [values.get(column, "") for column in OURS]


class TestDoneLinks(unittest.TestCase):

    def test_a_row_with_no_errors_is_done(self):
        values = [OURS, row(complaint_cell_value=LINK_A)]

        links, error = done_links(values, None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_a_download_error_makes_the_row_unusable(self):
        values = [OURS, row(complaint_cell_value=LINK_A, download_error="download: 404", expert_fit="not_fit")]

        links, error = done_links(values, "expert_fit")

        self.assertIsNone(error)
        self.assertEqual(links, set())

    def test_an_extract_error_makes_the_row_unusable(self):
        values = [OURS, row(complaint_cell_value=LINK_A, extract_error="llm: timeout", expert_fit="not_fit")]

        links, error = done_links(values, "expert_fit")

        self.assertIsNone(error)
        self.assertEqual(links, set())

    def test_missing_error_columns_count_as_blank(self):
        values = [OLDER, [LINK_A, "", "not_fit"]]

        links, error = done_links(values, "fit_label")

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_blank_fit_with_a_fit_field_makes_the_row_unusable(self):
        values = [OURS, row(complaint_cell_value=LINK_A, expert_fit="")]

        links, error = done_links(values, "expert_fit")

        self.assertIsNone(error)
        self.assertEqual(links, set())

    def test_blank_fit_without_a_fit_field_still_counts(self):
        values = [OURS, row(complaint_cell_value=LINK_A, expert_fit="")]

        links, error = done_links(values, None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_a_tab_without_the_fit_column_is_not_checked_for_it(self):
        values = [["complaint_cell_value", "download_error"], [LINK_A, ""]]

        links, error = done_links(values, "expert_fit")

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_one_usable_row_among_several_of_the_same_complaint_is_done(self):
        values = [
            OURS,
            row(complaint_cell_value=LINK_A, download_error="download: 404", expert_fit="not_fit"),
            row(complaint_cell_value=LINK_A, expert_fit="not_fit"),
            row(complaint_cell_value=LINK_A, expert_fit=""),
        ]

        links, error = done_links(values, "expert_fit")

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_the_header_with_a_bom_and_spaces_is_read(self):
        header = [" \ufeffcomplaint_cell_value ", "\ufeffdownload_error", "extract_error "]
        values = [header, [LINK_A, "", ""]]

        links, error = done_links(values, None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_links_are_stripped(self):
        values = [OURS, row(complaint_cell_value=f"  {LINK_A}  ")]

        links, error = done_links(values, None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})

    def test_a_blank_link_is_not_counted(self):
        values = [OURS, row(complaint_cell_value="  ")]

        links, error = done_links(values, None)

        self.assertIsNone(error)
        self.assertEqual(links, set())

    def test_a_tab_without_the_link_column_is_an_error(self):
        values = [["row_index", "download_error"], [2, ""]]

        links, error = done_links(values, None)

        self.assertIsNone(links)
        self.assertIn(LINK_COLUMN, error)

    def test_an_empty_tab_is_an_error(self):
        links, error = done_links([], None)

        self.assertIsNone(links)
        self.assertIn("empty", error)

    def test_a_tab_with_only_a_header_is_an_error(self):
        links, error = done_links([OURS], None)

        self.assertIsNone(links)
        self.assertIn("header", error)


class TestReadDoneLinks(unittest.TestCase):

    def service(self, tabs: dict[str, list[list[str]]]) -> FakeService:
        return FakeService({SHEET: tabs})

    def read(self, service: FakeService, done_tabs: list[str], titles: list[str] | None = None,
             fit_field: str | None = "expert_fit"):
        if titles is None:
            titles = list(service.sheets[SHEET])
        return read_done_links(service, SHEET, INPUT_TAB, done_tabs, titles, fit_field)

    def test_two_done_tabs_are_read_into_one_set(self):
        service = self.service({
            INPUT_TAB: [["Complaint Link"], [LINK_A]],
            DONE_TAB: [OURS, row(complaint_cell_value=LINK_A)],
            SECOND_DONE_TAB: [OURS, row(complaint_cell_value=LINK_B, expert_fit="not_fit")],
        })

        links, tabs, error = self.read(service, [DONE_TAB, SECOND_DONE_TAB], fit_field=None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A, LINK_B})
        self.assertEqual(tabs, [DONE_TAB, SECOND_DONE_TAB])

    def test_each_tab_is_read_once(self):
        service = self.service({
            INPUT_TAB: [["Complaint Link"], [LINK_A]],
            DONE_TAB: [OURS, row(complaint_cell_value=LINK_A)],
        })

        links, tabs, error = self.read(service, [DONE_TAB, DONE_TAB], fit_field=None)

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A})
        self.assertEqual(tabs, [DONE_TAB])
        done_reads = [entry for entry in service.reads if "'" + DONE_TAB + "'" in entry["range"]]
        self.assertEqual(len(done_reads), 1)

    def test_an_unknown_tab_is_an_error_that_lists_the_real_tabs(self):
        service = self.service({INPUT_TAB: [["Complaint Link"], [LINK_A]]})

        links, _tabs, error = self.read(service, ["Only a header"])

        self.assertIsNone(links)
        self.assertIn("Only a header", error)
        self.assertIn(INPUT_TAB, error)

    def test_the_input_tab_as_a_done_tab_is_an_error(self):
        service = self.service({INPUT_TAB: [["Complaint Link"], [LINK_A]]})

        links, _tabs, error = self.read(service, [INPUT_TAB])

        self.assertIsNone(links)
        self.assertIn("input tab", error)

    def test_a_header_only_done_tab_is_an_error(self):
        service = self.service({
            INPUT_TAB: [["Complaint Link"], [LINK_A]],
            DONE_TAB: [OURS],
        })

        links, _tabs, error = self.read(service, [DONE_TAB])

        self.assertIsNone(links)
        self.assertIn("header", error)

    def test_an_unreadable_tab_is_an_error(self):
        service = self.service({
            INPUT_TAB: [["Complaint Link"], [LINK_A]],
            DONE_TAB: [OURS, row(complaint_cell_value=LINK_A)],
        })

        with patch("enrichment.done_rows.get_sheet_values", return_value=(None, "boom")):
            links, _tabs, error = self.read(service, [DONE_TAB])

        self.assertIsNone(links)
        self.assertIn("boom", error)

    def test_an_older_system_tab_without_our_columns_works(self):
        service = self.service({
            INPUT_TAB: [["Complaint Link"], [LINK_C]],
            DONE_TAB: [OLDER, [LINK_A, "", "not_fit"]],
            SECOND_DONE_TAB: [OURS, row(complaint_cell_value=LINK_B, expert_fit="not_fit")],
        })

        links, _tabs, error = self.read(service, [DONE_TAB, SECOND_DONE_TAB])

        self.assertIsNone(error)
        self.assertEqual(links, {LINK_A, LINK_B})
