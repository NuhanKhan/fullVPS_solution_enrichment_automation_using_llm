import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import requests

from enrichment.config import (
    LOCAL_OCR_BUSY_WAITS,
    LOCAL_OCR_PROVIDER,
    LOCAL_OCR_TIMEOUT,
    LOCAL_OCR_UNREACHABLE_WAITS,
)
from enrichment.local_ocr import (
    LocalOcrClient,
    check_health,
    parse_ocr_reply,
    read_pdf,
)

BASE_URL = "http://127.0.0.1:8200"


def response(status_code=200, data=None, text=""):
    return SimpleNamespace(status_code=status_code, json=lambda: data, text=text)


class TestParseOcrReply(unittest.TestCase):

    def test_parse_reply_joins_pages_with_newline_and_returns_page_count_and_meta(self):
        text, pages, meta, error = parse_ocr_reply(
            {"pages": ["first", "second"], "page_count": 2, "looped_pages": 1, "seconds": 1.25}
        )

        self.assertEqual(text, "first\nsecond")
        self.assertEqual(pages, 2)
        self.assertEqual(meta, {"provider": LOCAL_OCR_PROVIDER, "looped_pages": 1, "seconds": 1.25})
        self.assertIsNone(error)

    def test_parse_reply_without_pages_is_an_error(self):
        for data in ({}, {"pages": []}):
            with self.subTest(data=data):
                text, pages, _meta, error = parse_ocr_reply(data)

                self.assertIsNone(text)
                self.assertEqual(pages, 0)
                self.assertEqual(error, "local reply has no pages")

    def test_parse_reply_with_only_blank_pages_is_an_error(self):
        text, pages, _meta, error = parse_ocr_reply({"pages": ["  ", "\n"], "page_count": 2})

        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertEqual(error, "local OCR returned no text")

    def test_parse_ocr_reply_decodes_html_entities_like_the_mistral_path(self):
        text, _pages, _meta, error = parse_ocr_reply(
            {"pages": ["Smith &amp; Jones", "&quot;quoted&quot;"], "page_count": 2}
        )

        self.assertEqual(text, 'Smith & Jones\n"quoted"')
        self.assertIsNone(error)

    def test_angle_bracket_email_survives_entity_decoding(self):
        text, _pages, _meta, error = parse_ocr_reply(
            {"pages": ["Contact <jane@example.com>"], "page_count": 1}
        )

        self.assertEqual(text, "Contact <jane@example.com>")
        self.assertIsNone(error)


class TestReadPdf(unittest.TestCase):

    def client(self):
        return LocalOcrClient(BASE_URL, LOCAL_OCR_TIMEOUT)

    def test_read_pdf_posts_the_bytes_and_returns_the_text(self):
        reply = response(200, {"pages": ["a page"], "page_count": 1, "looped_pages": 0, "seconds": 0.4})

        with patch("enrichment.local_ocr.requests.post", return_value=reply) as post:
            text, pages, meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        post.assert_called_once_with(
            f"{BASE_URL}/ocr", data=b"%PDF-1.7 body",
            headers={"Content-Type": "application/pdf"}, timeout=LOCAL_OCR_TIMEOUT,
        )
        self.assertEqual(text, "a page")
        self.assertEqual(pages, 1)
        self.assertEqual(meta["provider"], LOCAL_OCR_PROVIDER)
        self.assertIsNone(error)

    def test_unreachable_service_is_tried_again_after_each_wait_then_named_in_the_error(self):
        with patch("enrichment.local_ocr.requests.post", side_effect=requests.ConnectionError("refused")) as post, \
                patch("enrichment.local_ocr.time.sleep") as sleep:
            text, pages, _meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        self.assertEqual(post.call_count, len(LOCAL_OCR_UNREACHABLE_WAITS) + 1)
        self.assertEqual(sleep.call_args_list, [call(wait) for wait in LOCAL_OCR_UNREACHABLE_WAITS])
        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertEqual(error, f"local OCR service not reachable at {BASE_URL}")

    def test_busy_503_is_tried_again_after_each_busy_wait(self):
        busy = response(503, {"error": "busy"})
        ok = response(200, {"pages": ["scan"], "page_count": 1, "looped_pages": 0, "seconds": 0.2})

        with patch("enrichment.local_ocr.requests.post", side_effect=[busy, busy, ok]) as post, \
                patch("enrichment.local_ocr.time.sleep") as sleep:
            text, pages, _meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(wait) for wait in LOCAL_OCR_BUSY_WAITS])
        self.assertEqual((text, pages, error), ("scan", 1, None))

    def test_timeout_is_an_error_at_once_and_is_not_repeated(self):
        with patch("enrichment.local_ocr.requests.post", side_effect=requests.Timeout("timed out")) as post:
            text, pages, _meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        self.assertEqual(post.call_count, 1)
        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertEqual(error, f"local OCR timed out after {LOCAL_OCR_TIMEOUT} s")

    def test_other_http_error_names_the_status(self):
        with patch("enrichment.local_ocr.requests.post",
                   return_value=response(500, text="reader exploded")):
            text, _pages, _meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        self.assertIsNone(text)
        self.assertEqual(error, "local OCR answered 500: reader exploded")

    def test_other_http_error_cuts_a_long_body_to_200_characters(self):
        with patch("enrichment.local_ocr.requests.post",
                   return_value=response(500, text="x" * 500)):
            text, _pages, _meta, error = read_pdf(self.client(), b"%PDF-1.7 body")

        self.assertIsNone(text)
        self.assertEqual(error, "local OCR answered 500: " + "x" * 200)


class TestCheckHealth(unittest.TestCase):

    def test_health_ok_and_health_down(self):
        client = LocalOcrClient(BASE_URL, LOCAL_OCR_TIMEOUT)
        ok = response(200, {"ok": True, "workers": 3})

        with patch("enrichment.local_ocr.requests.get", return_value=ok) as get:
            self.assertIsNone(check_health(client))

        get.assert_called_once_with(f"{BASE_URL}/health", timeout=10)

        with patch("enrichment.local_ocr.requests.get",
                   side_effect=requests.ConnectionError("refused")):
            self.assertIsNotNone(check_health(client))

        with patch("enrichment.local_ocr.requests.get",
                   return_value=response(503, {"ok": False, "error": "starting"})):
            error = check_health(client)

        self.assertIn("not ready", error)
        self.assertIn("starting", error)

    def test_health_200_with_ok_false_is_an_error(self):
        client = LocalOcrClient(BASE_URL, LOCAL_OCR_TIMEOUT)

        with patch("enrichment.local_ocr.requests.get",
                   return_value=response(200, {"ok": False, "error": "pipeline is starting"})):
            error = check_health(client)

        self.assertIsNotNone(error)
        self.assertIn("pipeline is starting", error)


if __name__ == "__main__":
    unittest.main()
