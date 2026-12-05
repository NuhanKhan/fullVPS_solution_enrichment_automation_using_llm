import ast
import sys
import unittest
from pathlib import Path

from ocr_service.pages import (
    build_reply,
    check_request,
    clean_page,
    collapse_loops,
    find_loops,
    tables_to_text,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = REPO_ROOT / "ocr_service"


class TestFindLoops(unittest.TestCase):

    def test_phrase_repeated_15_times_counts_as_one_loop(self):
        self.assertEqual(find_loops("and the People " * 15), 1)

    def test_phrase_repeated_14_times_is_not_a_loop(self):
        self.assertEqual(find_loops("and the People " * 14), 0)

    def test_dot_leaders_and_underscores_are_not_loops(self):
        self.assertEqual(find_loops("." * 60), 0)
        self.assertEqual(find_loops("_" * 40), 0)
        self.assertEqual(find_loops("| --- |" * 20), 0)


class TestCollapseLoops(unittest.TestCase):

    def test_collapse_keeps_one_copy_and_the_text_around_it(self):
        text = "Count I. " + "and the People " * 30 + "WHEREFORE"

        collapsed = collapse_loops(text)

        self.assertEqual(collapsed, "Count I. and the People WHEREFORE")
        self.assertEqual(find_loops(collapsed), 0)


class TestTablesToText(unittest.TestCase):

    def test_table_becomes_one_line_per_row_with_cells_joined_by_bars(self):
        table = ("<table border=1 style='margin: auto; word-wrap: break-word;'>"
                 "<tr><td style='text-align: center; word-wrap: break-word;'>Date</td>"
                 "<td style='text-align: center; word-wrap: break-word;'>Amount</td></tr>"
                 "<tr><td style='text-align: center; word-wrap: break-word;'>2020</td>"
                 "<td style='text-align: center; word-wrap: break-word;'>100</td></tr>"
                 "</table>")

        self.assertEqual(tables_to_text(table), "\nDate | Amount\n2020 | 100\n")

    def test_colspan_and_rowspan_cells_give_their_text_once(self):
        table = ("<table border=0 style='margin: auto; word-wrap: break-word;'>"
                 "<tr><td colspan=\"2\">Total</td></tr>"
                 "<tr><td rowspan=\"2\">Group</td><td>One</td></tr>"
                 "<tr><td rowspan=\"1\" colspan=\"1\">Two</td></tr>"
                 "</table>")

        converted = tables_to_text(table)

        self.assertEqual(converted, "\nTotal\nGroup | One\nTwo\n")
        self.assertEqual(converted.count("Total"), 1)
        self.assertEqual(converted.count("Group"), 1)

    def test_line_breaks_and_spaces_inside_a_cell_become_one_space(self):
        table = "<table><tr><td>  Smith   and\n\tJones  </td></tr></table>"

        self.assertEqual(tables_to_text(table), "\nSmith and Jones\n")

    def test_row_of_only_empty_cells_is_dropped(self):
        table = ("<table><tr><td></td><td>   </td></tr>"
                 "<tr><td>a</td><td>b</td></tr></table>")

        self.assertEqual(tables_to_text(table), "\na | b\n")

    def test_empty_cell_in_a_row_with_text_is_kept(self):
        table = "<table><tr><td>a</td><td></td><td>c</td></tr></table>"

        self.assertEqual(tables_to_text(table), "\na |  | c\n")

    def test_text_right_after_a_table_starts_on_its_own_line(self):
        table = "<table><tr><td>a</td></tr></table>Next"

        self.assertEqual(tables_to_text(table), "\na\nNext")

    def test_text_outside_tables_is_unchanged_including_angle_bracket_emails(self):
        page = ("Contact <jane@example.com> before\n"
                "<table><tr><td>a</td></tr></table>\n"
                "Contact <jane@example.com> after")

        self.assertEqual(tables_to_text(page),
                         "Contact <jane@example.com> before\n\na\n\n"
                         "Contact <jane@example.com> after")

    def test_email_in_angle_brackets_inside_a_cell_is_kept(self):
        table = "<table><tr><td><jane@example.com></td></tr></table>"

        self.assertEqual(tables_to_text(table), "\n<jane@example.com>\n")

    def test_two_tables_on_one_page_are_both_converted(self):
        page = ("<table><tr><td>one</td></tr></table>middle"
                "<table><tr><td>two</td></tr></table>")

        self.assertEqual(tables_to_text(page), "\none\nmiddle\ntwo\n")

    def test_unclosed_table_runs_to_the_end_of_the_page(self):
        page = "before<table><tr><td>a</td></tr>"

        self.assertEqual(tables_to_text(page), "before\na\n")

    def test_th_cells_and_thead_tbody_wrappers_are_handled_like_td_rows(self):
        table = ("<table><thead><tr><th>Date</th><th>Amount</th></tr></thead>"
                 "<tbody><tr><td>2020</td><td>100</td></tr></tbody></table>")

        self.assertEqual(tables_to_text(table), "\nDate | Amount\n2020 | 100\n")

    def test_table_tags_in_capitals_are_converted(self):
        table = "<TABLE BORDER=1><TR><TD>a</TD></TR></TABLE>"

        self.assertEqual(tables_to_text(table), "\na\n")

    def test_closing_tag_in_capitals_ends_the_table_before_the_text_after_it(self):
        page = "<TABLE><TR><TD>a</TD></TR></TABLE>Next <jane@example.com>"

        self.assertEqual(tables_to_text(page), "\na\nNext <jane@example.com>")

    def test_entities_are_left_for_the_client(self):
        table = "<table><tr><td>Smith &amp; Jones</td></tr></table>"

        self.assertEqual(tables_to_text(table), "\nSmith &amp; Jones\n")

    def test_page_without_tables_is_returned_unchanged(self):
        page = "Plain text <not a table> with a tag-like word &amp; an email <jane@example.com>"

        self.assertEqual(tables_to_text(page), page)


class TestCleanPage(unittest.TestCase):

    def test_clean_page_removes_image_tags_and_div_tags_but_keeps_their_text(self):
        text = ('<div style="text-align: center;">Middle</div>'
                '<img src="imgs/img_in_image_box_1.jpg" alt="Image" width="38%" />after')

        self.assertEqual(clean_page(text), "Middleafter")

    def test_clean_page_turns_tables_into_plain_text(self):
        table = "<table><tr><td>Count</td><td>Damages</td></tr></table>"

        self.assertEqual(clean_page(table), "\nCount | Damages\n")

    def test_clean_page_removes_an_image_inside_a_cell_and_converts_the_table(self):
        table = ('<table><tr><td>'
                 '<img src="imgs/img_in_image_box_1.jpg" alt="Image" width="38%" />Total'
                 '</td><td>100</td></tr></table>')

        self.assertEqual(clean_page(table), "\nTotal | 100\n")


class TestBuildReply(unittest.TestCase):

    def test_build_reply_counts_pages_and_looped_pages(self):
        reply = build_reply(["plain page", "and the People " * 15], 1.5)

        self.assertEqual(reply["page_count"], 2)
        self.assertEqual(reply["looped_pages"], 1)
        self.assertEqual(reply["pages"][0], "plain page")
        self.assertEqual(reply["pages"][1], "and the People ")
        self.assertEqual(reply["seconds"], 1.5)

    def test_build_reply_does_not_count_a_row_of_repeated_empty_cells_as_a_loop(self):
        empty_cell = "<td style='text-align: center; word-wrap: break-word;'></td>"
        page = ("<table border=1 style='margin: auto; word-wrap: break-word;'><tr>"
                + empty_cell * 20 + "</tr></table>")

        reply = build_reply([page], 1.0)

        self.assertEqual(reply["looped_pages"], 0)

    def test_build_reply_still_counts_a_looped_phrase_inside_a_cell(self):
        # The words around the phrase survive the cell's end trim, so the last copy keeps its
        # trailing space and the run is still 15 whole copies for the loop pattern.
        cell = "Count I. " + "and the People " * 15 + "WHEREFORE"
        page = f"<table><tr><td>{cell}</td></tr></table>"

        reply = build_reply([page], 1.0)

        self.assertEqual(reply["looped_pages"], 1)
        self.assertEqual(reply["pages"][0].count("and the People"), 1)


class TestCheckRequest(unittest.TestCase):

    def test_check_request_refuses_empty_body_non_pdf_and_too_large(self):
        self.assertEqual(check_request(b"", 100), "empty body")
        self.assertEqual(check_request(b"hello", 100), "not a pdf")
        self.assertEqual(check_request(b"%PDF-" + b"x" * 100, 50),
                         "too large: 105 bytes, limit 50")
        self.assertIsNone(check_request(b"%PDF-1.7 body", 100))

    def test_check_request_accepts_a_body_exactly_at_the_limit_and_refuses_one_byte_more(self):
        exactly = b"%PDF-" + b"x" * 95

        self.assertIsNone(check_request(exactly, 100))
        self.assertEqual(check_request(exactly + b"x", 100), "too large: 101 bytes, limit 100")


class TestServiceModulesUseTheStandardLibraryOnly(unittest.TestCase):

    def module_level_imports(self, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".", 1)[0])
        return names

    def test_pages_and_server_import_only_the_standard_library(self):
        allowed = set(sys.stdlib_module_names) | {"ocr_service"}
        for name in ("pages.py", "server.py"):
            with self.subTest(module=name):
                imports = self.module_level_imports(SERVICE_DIR / name)
                self.assertTrue(imports)
                outside = imports - allowed
                self.assertEqual(outside, set())


if __name__ == "__main__":
    unittest.main()
