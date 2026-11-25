import unittest
from types import SimpleNamespace
from unittest.mock import patch

from enrichment.native_text import extract_native_text
from enrichment.pdf_text import extract_native_text as pdf_text_extract_native_text
from tests.pdf_fixtures import make_pdf


class TestNativeText(unittest.TestCase):

    def test_pdf_text_still_exposes_the_moved_function(self):
        self.assertIs(pdf_text_extract_native_text, extract_native_text)

    def test_one_page_pdf_gives_its_text_and_page_count(self):
        text, pages, error = extract_native_text(make_pdf([["hello world"]]))

        self.assertIsNone(error)
        self.assertEqual(text.strip(), "hello world")
        self.assertEqual(pages, 1)

    def test_every_page_ends_with_a_form_feed(self):
        text, pages, error = extract_native_text(make_pdf([["first page"], None, ["third page"]]))

        self.assertIsNone(error)
        self.assertEqual(pages, 3)
        self.assertEqual([page.strip() for page in text.split("\f")], ["first page", "", "third page", ""])

    def test_a_form_feed_inside_a_page_does_not_make_two_pages(self):
        page = SimpleNamespace(extract_text=lambda: "left\fright")
        with patch("enrichment.native_text.PdfReader", return_value=SimpleNamespace(pages=[page])):
            text, pages, error = extract_native_text(b"%PDF-1.7")

        self.assertEqual((text, pages, error), ("left\nright\f", 1, None))

    def test_broken_pdf_is_an_error(self):
        text, pages, error = extract_native_text(b"%PDF-1.7 broken")

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertTrue(error)


if __name__ == "__main__":
    unittest.main()
