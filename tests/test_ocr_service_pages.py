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


class TestCleanPage(unittest.TestCase):

    def test_clean_page_removes_image_tags_and_div_tags_but_keeps_their_text(self):
        text = ('<div style="text-align: center;">Middle</div>'
                '<img src="imgs/img_in_image_box_1.jpg" alt="Image" width="38%" />after')

        self.assertEqual(clean_page(text), "Middleafter")

    def test_clean_page_keeps_html_tables_unchanged(self):
        table = "<table><tr><td>Count</td><td>Damages</td></tr></table>"

        self.assertEqual(clean_page(table), table)


class TestBuildReply(unittest.TestCase):

    def test_build_reply_counts_pages_and_looped_pages(self):
        reply = build_reply(["plain page", "and the People " * 15], 1.5)

        self.assertEqual(reply["page_count"], 2)
        self.assertEqual(reply["looped_pages"], 1)
        self.assertEqual(reply["pages"][0], "plain page")
        self.assertEqual(reply["pages"][1], "and the People ")
        self.assertEqual(reply["seconds"], 1.5)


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
