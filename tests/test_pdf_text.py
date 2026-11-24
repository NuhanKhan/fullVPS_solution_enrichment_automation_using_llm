import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import httpx2
from mistralai.client.errors import SDKError

from enrichment.pdf_text import (
    cap_text,
    get_pdf_text,
    is_ocr_busy,
    needs_ocr,
    ocr_pdf,
    strip_wrapper,
)


class TestStripWrapper(unittest.TestCase):

    def test_clean_pdf_is_unchanged(self):
        result = strip_wrapper(b"%PDF-1.7 hello")
        self.assertEqual(result, (b"%PDF-1.7 hello", None))

    def test_pdf_with_wrapper_is_stripped(self):
        result = strip_wrapper(b"some wrapper %PDF-1.7 hello")
        self.assertEqual(result, (b"%PDF-1.7 hello", None))

    def test_pdf_without_header_raises_error(self):
        result = strip_wrapper(b"no pdf header here")
        self.assertIsNone(result[0])
        self.assertIsNotNone(result[1])  # Ensure an error message is returned

class TestNeedsOcr(unittest.TestCase):

    def test_normal_text_does_not_need_ocr(self):
        text = "a" * 500
        self.assertFalse(needs_ocr(text, 1))

    def test_almost_empty_text_needs_ocr(self):
        text = "a" * 20
        self.assertTrue(needs_ocr(text, 1))

    def test_whitespace_only_needs_ocr(self):
        text = " \n" * 1000
        self.assertTrue(needs_ocr(text, 5))

    def test_scanned_pdf_with_stamps_needs_ocr(self):
        # 40 pages, only 8 real chars per page
        text = "a" * 320
        self.assertTrue(needs_ocr(text, 40))

    def test_scan_with_only_filing_stamps_padded_by_spaces_needs_ocr(self):
        # Real case: NJ e-filed scan, 54 pages, each page is 190 spaces plus the court stamp
        page = " " * 190 + "\n OCN-L-002715-26   09/10/2026 9:46:06 AM   Pg 1 of 54   Trans ID: LCV20262401754 \n"
        self.assertTrue(needs_ocr(page * 54, 54))

    def test_short_real_letter_does_not_need_ocr(self):
        # 1 page, 250 chars, real text
        text = "a" * 250
        self.assertFalse(needs_ocr(text, 1))



class TestCapText(unittest.TestCase):

    def test_long_text_keeps_head_and_tail(self):
        result = cap_text("abcdefghijklmnop", 10)
        self.assertEqual(result, "abcdefgnop")

    def test_short_text_is_unchanged(self):
        result = cap_text("abcdef", 10)
        self.assertEqual(result, "abcdef")

    def test_text_at_exact_limit_is_unchanged(self):
        result = cap_text("abcdefghij", 10)
        self.assertEqual(result, "abcdefghij")


def sdk_error(status_code: int, message: str = "request failed") -> SDKError:
    response = httpx2.Response(
        status_code,
        text=message,
        headers={"content-type": "application/json"},
    )
    return SDKError(message, response)


def ocr_response(markdown: str, pages: int) -> SimpleNamespace:
    page_objects = [SimpleNamespace(markdown=markdown) for _ in range(pages)]
    return SimpleNamespace(pages=page_objects, usage_info=SimpleNamespace(pages_processed=pages))


class FakeOcr:
    """Stands in for client.ocr: answers with each effect in order."""

    def __init__(self, effects: list):
        self.effects = effects
        self.calls = 0

    def process(self, **kwargs):
        effect = self.effects[self.calls]
        self.calls += 1
        if isinstance(effect, Exception):
            raise effect
        return effect


def fake_client(effects: list) -> SimpleNamespace:
    return SimpleNamespace(ocr=FakeOcr(effects))


class TestIsOcrBusy(unittest.TestCase):

    def test_only_a_503_from_the_sdk_counts_as_busy(self):
        self.assertTrue(is_ocr_busy(sdk_error(503)))

    def test_other_http_errors_are_not_busy(self):
        for status_code in (429, 500, 502, 504):
            with self.subTest(status_code=status_code):
                self.assertFalse(is_ocr_busy(sdk_error(status_code)))

    def test_a_timeout_is_not_busy(self):
        self.assertFalse(is_ocr_busy(TimeoutError("timed out")))

    def test_an_ordinary_exception_whose_text_contains_503_is_not_busy(self):
        self.assertFalse(is_ocr_busy(Exception("upstream answered 503 Service Unavailable")))


class TestOcrBusyRetry(unittest.TestCase):

    def test_busy_reader_is_asked_again_and_succeeds(self):
        client = fake_client([sdk_error(503, "high load"), ocr_response("a page", 1)])

        with patch("enrichment.pdf_text.time.sleep") as sleep:
            text, pages, error = ocr_pdf(client, b"%PDF-1.7 body")

        self.assertEqual(client.ocr.calls, 2)
        self.assertEqual(sleep.call_args_list, [call(15)])
        self.assertEqual(text, "a page\n")
        self.assertEqual(pages, 1)
        self.assertIsNone(error)

    def test_gives_up_after_the_waits(self):
        busy = sdk_error(503, "high load")
        client = fake_client([busy, busy, busy])

        with patch("enrichment.pdf_text.time.sleep") as sleep:
            text, pages, error = ocr_pdf(client, b"%PDF-1.7 body")

        self.assertEqual(client.ocr.calls, 3)
        self.assertEqual(sleep.call_args_list, [call(15), call(45)])
        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertEqual(error, str(busy))

    def test_other_errors_are_never_repeated(self):
        client = fake_client([sdk_error(500, "server error")])

        with patch("enrichment.pdf_text.time.sleep") as sleep:
            text, pages, error = ocr_pdf(client, b"%PDF-1.7 body")

        self.assertEqual(client.ocr.calls, 1)
        sleep.assert_not_called()
        self.assertIsNone(text)
        self.assertEqual(pages, 0)
        self.assertIn("server error", error)

    def test_pages_are_counted_once_after_a_busy_answer(self):
        client = fake_client([sdk_error(503, "high load"), ocr_response("scan", 3)])

        with patch("enrichment.pdf_text.time.sleep"):
            _, pages, error = ocr_pdf(client, b"%PDF-1.7 body")

        self.assertIsNone(error)
        self.assertEqual(pages, 3)

    def test_warning_has_no_link(self):
        client = fake_client([sdk_error(503, "high load"), ocr_response("a page", 1)])

        with patch("enrichment.pdf_text.time.sleep"), self.assertLogs(level="WARNING") as captured:
            ocr_pdf(client, b"%PDF-1.7 body")

        warning = "\n".join(captured.output)
        self.assertIn("busy", warning)
        self.assertNotIn("http", warning)
        self.assertNotIn("example.com", warning)


class FakeSteps:

    def __init__(self):
        self.recorded = []

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float, detail: str) -> None:
        self.recorded.append((step, status, cost, detail))


# Real pypdf errors: the PDF is fine for other readers, one page of it is too odd for pypdf
PAGE_TREE_ERROR = "Maximum page tree depth reached: 101 > 100."
ARITHMETIC_ERROR = "unsupported operand type(s) for +: 'float' and 'IndirectObject'"


class TestUnreadablePdfIsReadAsAScan(unittest.TestCase):

    def read(self, native_error: str, effects: list) -> tuple[dict, SimpleNamespace, FakeSteps]:
        client = fake_client(effects)
        steps = FakeSteps()
        with patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 body", None)), \
                patch("enrichment.pdf_text.read_native_text", return_value=(None, 0, native_error, 0, 10)):
            result = get_pdf_text(client, "https://example.com/a.pdf", steps)
        return (result, client, steps)

    def test_pdf_the_reader_fails_on_is_read_as_a_scan(self):
        for native_error in (PAGE_TREE_ERROR, ARITHMETIC_ERROR):
            with self.subTest(native_error=native_error):
                result, client, _ = self.read(native_error, [ocr_response("a page", 3)])

                self.assertEqual(client.ocr.calls, 1)
                self.assertIsNone(result["error"])
                self.assertEqual(result["source"], "ocr")
                self.assertIn("a page", result["text"])
                self.assertAlmostEqual(result["cost"], 3 * 0.002)

    def test_both_steps_are_recorded(self):
        _, _, steps = self.read(PAGE_TREE_ERROR, [ocr_response("a page", 3)])

        self.assertEqual([(step, status) for step, status, _, _ in steps.recorded],
                         [("download", "ok"), ("native_text", "failed"), ("ocr", "ok")])
        self.assertEqual(steps.recorded[1][3], f"native: {PAGE_TREE_ERROR}")
        self.assertAlmostEqual(steps.recorded[2][2], 3 * 0.002)

    def test_failed_scan_says_both_reasons(self):
        result, _, _ = self.read(PAGE_TREE_ERROR, [sdk_error(400, "bad file")])

        self.assertTrue(result["error"].startswith("ocr: "), result["error"])
        self.assertIn("native: " + PAGE_TREE_ERROR, result["error"])
        self.assertEqual(result["cost"], 0.0)

    def test_timeout_and_worker_failures_are_never_paid_for(self):
        for native_error in ("timed out after 300 s", "worker exited with code -9",
                             "worker printed no text (exit code 0)", "worker could not start: no memory"):
            with self.subTest(native_error=native_error):
                result, client, _ = self.read(native_error, [ocr_response("a page", 3)])

                self.assertEqual(client.ocr.calls, 0)
                self.assertEqual(result["error"], f"native: {native_error}")
                self.assertEqual(result["cost"], 0.0)
