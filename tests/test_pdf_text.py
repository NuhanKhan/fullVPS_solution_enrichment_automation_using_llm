import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import httpx2
from mistralai.client.errors import SDKError

from enrichment.config import (
    ENOUGH_REAL_PAGES,
    LOCAL_OCR_PROVIDER,
    LOCAL_OCR_TIMEOUT,
    LOCAL_OCR_URL,
    MIN_CHARS_PER_REAL_PAGE,
)
from enrichment.local_ocr import LocalOcrClient
from enrichment.page_text import is_real_page
from enrichment.pdf_text import (
    cap_text,
    clean_text,
    get_ocr_client,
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

    last_failed = False

    def __init__(self):
        self.recorded = []
        self.meta = []

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float, detail: str,
               meta=None, reservation=None) -> None:
        self.recorded.append((step, status, cost, detail))
        self.meta.append(meta)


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


# A made-up complaint page: about 1,000 visible characters of plain English
REAL_PAGE = (
    "The plaintiff brings this action for damages against the defendant and alleges that the "
    "defendant was responsible for the repair of the stairs in the building. On the day of the "
    "accident the plaintiff was walking to the exit and was injured when a step of the stairs "
    "gave way. "
) * 5
SHORT_PAGE = "IN THE COURT OF COMMON PLEAS. Notice to the defendant: you have been sued in this court."
# The shape of a real case: the same court stamp on every page of a scan, 233 visible characters
STAMP_PAGE = (
    "Filed and attested by the office of judicial records in the county and state where this is "
    "Case ID 260901234 Control No 26091234 Page 1 of 10 "
) * 2
# A text layer whose letters are mapped wrongly: long, and no word of it is English
GARBLED_PAGE = "Wkh sodlqwlii eulqjv wklv dfwlrq iru gdpdjhv djdlqvw wkh ghihqgdqw dqg doohjhv " * 15
# A layer without any space between the words cannot be trusted either
GLUED_PAGE = "theplaintiffbringsthisactionfordamagesagainstthedefendant" * 20


def document(*pages: str) -> str:
    """The native text of a PDF as extract_native_text gives it: every page ends with a form feed."""

    text = ""
    for page in pages:
        text += page + "\f"
    return text


class TestIsRealPage(unittest.TestCase):

    def test_a_page_of_plain_text_is_real(self):
        self.assertTrue(is_real_page(REAL_PAGE))

    def test_stamps_short_pages_garbled_and_glued_text_are_not_real(self):
        for page in (STAMP_PAGE, SHORT_PAGE, GARBLED_PAGE, GLUED_PAGE, "", " \n" * 3000):
            with self.subTest(page=page[:30]):
                self.assertFalse(is_real_page(page))

    def test_only_visible_characters_count(self):
        padded = SHORT_PAGE + " " * 5000
        self.assertFalse(is_real_page(padded))

    def test_exactly_the_minimum_is_real_and_one_character_less_is_not(self):
        word = "the "
        enough = word * (MIN_CHARS_PER_REAL_PAGE // 3)
        self.assertEqual(len("".join(enough.split())), MIN_CHARS_PER_REAL_PAGE)
        self.assertTrue(is_real_page(enough))
        self.assertFalse(is_real_page(enough.rstrip()[:-1]))

    def test_the_share_of_common_words_decides_at_its_limit(self):
        # 10 of 100 words, then 9 of 100
        self.assertTrue(is_real_page("the " * 10 + "zzzzzzzzzz " * 90))
        self.assertFalse(is_real_page("the " * 9 + "zzzzzzzzzz " * 91))

    def test_common_words_count_in_upper_case_and_next_to_punctuation(self):
        self.assertTrue(is_real_page("THE, (OF) AND; " * 80))


class TestNeedsOcr(unittest.TestCase):

    def test_a_normal_document_does_not_need_ocr(self):
        self.assertFalse(needs_ocr(document(*[REAL_PAGE] * 12), 12))

    def test_one_real_page_does_not_need_ocr(self):
        self.assertFalse(needs_ocr(document(REAL_PAGE), 1))

    def test_no_text_needs_ocr(self):
        self.assertTrue(needs_ocr("", 5))
        self.assertTrue(needs_ocr(document("", "", ""), 3))

    def test_no_pages_needs_ocr(self):
        self.assertTrue(needs_ocr(REAL_PAGE, 0))

    def test_whitespace_only_needs_ocr(self):
        self.assertTrue(needs_ocr(document(*[" \n" * 1000] * 5), 5))

    def test_scan_with_a_few_characters_a_page_needs_ocr(self):
        self.assertTrue(needs_ocr(document(*["Pg 1 8"] * 40), 40))

    def test_scan_with_only_filing_stamps_padded_by_spaces_needs_ocr(self):
        # Real case: e-filed scan, 54 pages, each page is 190 spaces plus the court stamp
        page = " " * 190 + "\n OCN-L-002715-26   09/10/2026 9:46:06 AM   Pg 1 of 54   Trans ID: LCV20262401754 \n"
        self.assertTrue(needs_ocr(document(*[page] * 54), 54))

    def test_scan_with_a_long_stamp_on_every_page_needs_ocr(self):
        # Real case: 10 pages, 233 visible characters each, judged on the stamps alone
        self.assertGreater(len("".join(STAMP_PAGE.split())), 200)
        self.assertTrue(needs_ocr(document(*[STAMP_PAGE] * 10), 10))

    def test_scan_behind_one_cover_page_of_text_needs_ocr(self):
        # Real case: 5 pages, 742 characters on the first and 124 on each of the others
        self.assertTrue(needs_ocr(document(REAL_PAGE, *[STAMP_PAGE[:150]] * 4), 5))

    def test_garbled_text_layer_needs_ocr(self):
        self.assertTrue(needs_ocr(document(*[GARBLED_PAGE] * 18), 18))

    def test_a_complaint_with_scanned_exhibits_behind_it_does_not_need_ocr(self):
        # Ten real pages are the complaint, whatever the exhibits behind it are
        pages = [REAL_PAGE] * ENOUGH_REAL_PAGES + [""] * 90
        self.assertFalse(needs_ocr(document(*pages), 100))

    def test_one_real_page_fewer_than_enough_and_many_scans_needs_ocr(self):
        pages = [REAL_PAGE] * (ENOUGH_REAL_PAGES - 1) + [""] * 91
        self.assertTrue(needs_ocr(document(*pages), 100))

    def test_the_share_of_real_pages_decides_at_its_limit(self):
        self.assertFalse(needs_ocr(document(*[REAL_PAGE] * 3, *[STAMP_PAGE] * 7), 10))
        self.assertTrue(needs_ocr(document(*[REAL_PAGE] * 2, *[STAMP_PAGE] * 8), 10))

    def test_the_share_is_of_the_pages_of_the_pdf(self):
        self.assertTrue(needs_ocr(document(REAL_PAGE), 10))


class TestNativeTextLeavesNoPageMark(unittest.TestCase):

    def read(self, text: str, pages: int, effects: list) -> tuple[dict, FakeSteps]:
        steps = FakeSteps()
        with patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 body", None)), \
                patch("enrichment.pdf_text.read_native_text", return_value=(text, pages, None, 0, 10)):
            result = get_pdf_text(fake_client(effects), "https://example.com/a.pdf", steps)
        return (result, steps)

    def test_the_text_for_the_prompt_has_new_lines_between_pages(self):
        result, _steps = self.read(document(REAL_PAGE, REAL_PAGE), 2, [])

        self.assertEqual(result["source"], "native")
        self.assertEqual(result["text"], REAL_PAGE + "\n" + REAL_PAGE + "\n")

    def test_a_stamped_scan_is_read_by_ocr_and_its_text_is_used(self):
        result, steps = self.read(document(*[STAMP_PAGE] * 10), 10, [ocr_response("SCANNED TEXT", 10)])

        self.assertEqual((result["source"], result["error"]), ("ocr", None))
        self.assertIn("SCANNED TEXT", result["text"])
        self.assertNotIn("attested", result["text"])
        self.assertEqual([entry[0] for entry in steps.recorded], ["download", "native_text", "ocr"])


class TestCleanText(unittest.TestCase):

    def test_half_a_character_is_replaced_and_its_neighbours_are_kept(self):
        for half in ("\ud800", "\udb00", "\uda00", "\udd00"):
            with self.subTest(half=ascii(half)):
                self.assertEqual(clean_text(f"a{half}b"), "a\ufffdb")
                self.assertEqual(clean_text(f"a{half}"), "a\ufffd")
                self.assertEqual(clean_text(half + half), "\ufffd\ufffd")

    def test_two_halves_that_belong_together_become_the_real_character(self):
        self.assertEqual(clean_text("a\ud83d\ude00b"), "a\U0001f600b")

    def test_other_text_comes_back_unchanged(self):
        text = "Plain, \u00a7 1983, \u201cquoted\u201d, \U0001f600, \u4e2d\n\f\x00 end"

        self.assertEqual(clean_text(text), text)
        self.assertEqual(clean_text(""), "")

    def test_a_document_with_half_a_character_can_be_sent_to_the_ai(self):
        broken = REAL_PAGE + " \ud800"
        for source, text, client in (
            ("native", document(broken), None),
            ("ocr", document(STAMP_PAGE), SimpleNamespace(ocr=FakeOcr([ocr_response(broken, 1)]))),
        ):
            with self.subTest(source=source), \
                    patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 x", None)), \
                    patch("enrichment.pdf_text.read_native_text", return_value=(text, 1, None, 0, 10)):
                result = get_pdf_text(client, "https://example.com/a.pdf")

                self.assertEqual(result["source"], source)
                self.assertIn("\ufffd", result["text"])
                result["text"].encode("utf-8")


NO_OCR_ERROR = "ocr: scan not read (--claims-filter)"


class TestGetPdfTextNoOcr(unittest.TestCase):
    """A native_only row reads the text layer and never pays for OCR."""

    def read(self, text: str | None, pages: int, native_error: str | None = None,
             no_ocr: bool = True) -> tuple[dict, SimpleNamespace, FakeSteps]:
        client = fake_client([])
        steps = FakeSteps()
        with patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 body", None)), \
                patch("enrichment.pdf_text.read_native_text",
                      return_value=(text, pages, native_error, 0, 10)):
            result = get_pdf_text(client, "https://example.com/a.pdf", steps, no_ocr=no_ocr)
        return (result, client, steps)

    def test_a_scan_makes_no_ocr_call_and_fails_with_the_claims_error(self):
        result, client, steps = self.read(document(*[STAMP_PAGE] * 10), 10)

        self.assertEqual(client.ocr.calls, 0)
        self.assertEqual(result["error"], NO_OCR_ERROR)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["source"], "")
        self.assertEqual(result["cost"], 0.0)
        self.assertEqual([(step, status) for step, status, _, _ in steps.recorded],
                         [("download", "ok"), ("native_text", "ok"), ("ocr", "skipped")])
        self.assertEqual(steps.recorded[-1], ("ocr", "skipped", 0.0, "scan not read"))

    def test_a_pdf_the_reader_fails_on_is_not_paid_for_either(self):
        result, client, steps = self.read(None, 0, PAGE_TREE_ERROR)

        self.assertEqual(client.ocr.calls, 0)
        self.assertEqual(result["error"], NO_OCR_ERROR)
        self.assertEqual(result["cost"], 0.0)
        self.assertEqual(steps.recorded[-1][:2], ("ocr", "skipped"))

    def test_a_timeout_stays_the_native_error_it_is_today(self):
        result, client, _steps = self.read(None, 0, "timed out after 300 s")

        self.assertEqual(client.ocr.calls, 0)
        self.assertEqual(result["error"], "native: timed out after 300 s")
        self.assertEqual(result["cost"], 0.0)

    def test_a_native_pdf_is_read_as_today(self):
        result, client, steps = self.read(document(REAL_PAGE, REAL_PAGE), 2)

        self.assertEqual(client.ocr.calls, 0)
        self.assertIsNone(result["error"])
        self.assertEqual(result["source"], "native")
        self.assertIn(REAL_PAGE, result["text"])
        self.assertEqual([entry[0] for entry in steps.recorded], ["download", "native_text"])

    def test_without_no_ocr_a_scan_is_still_paid_for(self):
        with patch("enrichment.pdf_text.ocr_pdf", return_value=("scan text", 10, None)):
            result, _client, steps = self.read(document(*[STAMP_PAGE] * 10), 10, no_ocr=False)

        self.assertIsNone(result["error"])
        self.assertEqual(result["source"], "ocr")
        self.assertEqual(steps.recorded[-1][:2], ("ocr", "ok"))


class TestGetOcrClient(unittest.TestCase):

    def test_get_ocr_client_picks_mistral_or_local_and_refuses_anything_else(self):
        with patch("enrichment.pdf_text.get_mistral_client", return_value="mistral"):
            self.assertEqual(get_ocr_client("mistral"), "mistral")

        local = get_ocr_client("local")

        self.assertIsInstance(local, LocalOcrClient)
        self.assertEqual((local.base_url, local.timeout), (LOCAL_OCR_URL, LOCAL_OCR_TIMEOUT))

        with self.assertRaises(ValueError):
            get_ocr_client("other")


class FakeMonth:
    """A month whose reserve must not be called by the local OCR path."""

    def reserve(self, amount, note=""):
        raise AssertionError(f"local OCR must not reserve, got {amount} for {note}")

    def settle(self, reservation_id, recorded):
        raise AssertionError("local OCR must not settle a reservation")


class TestLocalOcrInGetPdfText(unittest.TestCase):

    LOCAL_REPLY = ("local scan", 3, {"provider": LOCAL_OCR_PROVIDER, "looped_pages": 0, "seconds": 0.5}, None)

    def read(self, reply, month=None) -> tuple[dict, FakeSteps, object]:
        client = LocalOcrClient(LOCAL_OCR_URL, LOCAL_OCR_TIMEOUT)
        steps = FakeSteps()
        with patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 body", None)), \
                patch("enrichment.pdf_text.read_native_text",
                      return_value=(document(*[STAMP_PAGE] * 3), 3, None, 0, 10)), \
                patch("enrichment.pdf_text.read_pdf", return_value=reply) as read_pdf:
            result = get_pdf_text(client, "https://example.com/a.pdf", steps, month=month)
        return (result, steps, read_pdf)

    def test_scan_read_locally_costs_nothing_and_reserves_nothing(self):
        result, _steps, read_pdf = self.read(self.LOCAL_REPLY, month=FakeMonth())

        read_pdf.assert_called_once()
        self.assertIsNone(result["error"])
        self.assertEqual(result["source"], "ocr")
        self.assertEqual(result["text"], "local scan")
        self.assertEqual(result["cost"], 0.0)

    def test_local_ocr_text_has_entities_decoded(self):
        reply = SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"pages": ["Smith &amp; Jones"], "page_count": 1,
                          "looped_pages": 0, "seconds": 0.1},
        )
        client = LocalOcrClient(LOCAL_OCR_URL, LOCAL_OCR_TIMEOUT)
        steps = FakeSteps()
        with patch("enrichment.pdf_text.download_pdf", return_value=(b"%PDF-1.7 body", None)), \
                patch("enrichment.pdf_text.read_native_text",
                      return_value=(document(*[STAMP_PAGE] * 3), 3, None, 0, 10)), \
                patch("enrichment.local_ocr.requests.post", return_value=reply):
            result = get_pdf_text(client, "https://example.com/a.pdf", steps)

        self.assertIsNone(result["error"])
        self.assertEqual(result["text"], "Smith & Jones")

    def test_scan_read_locally_records_an_ocr_step_with_the_local_provider_pages_and_looped_count(self):
        reply = ("local scan", 3, {"provider": LOCAL_OCR_PROVIDER, "looped_pages": 2, "seconds": 0.5}, None)

        _result, steps, _read_pdf = self.read(reply)

        self.assertEqual(steps.recorded[-1],
                         ("ocr", "ok", 0.0, "3 pages, 10 chars, local, 2 looped pages"))
        self.assertEqual(steps.meta[-1], {"provider": LOCAL_OCR_PROVIDER})

    def test_local_ocr_failure_is_an_ocr_error_and_no_mistral_call_is_made(self):
        failure = (None, 0, {}, "local OCR service not reachable at " + LOCAL_OCR_URL)

        with patch("enrichment.pdf_text.ocr_pdf") as mistral_ocr:
            result, steps, _read_pdf = self.read(failure)

        mistral_ocr.assert_not_called()
        self.assertTrue(result["error"].startswith("ocr: "), result["error"])
        self.assertIn("not reachable", result["error"])
        self.assertEqual(result["text"], "")
        self.assertEqual(result["source"], "")
        self.assertEqual(result["cost"], 0.0)
        self.assertEqual(steps.recorded[-1][:2], ("ocr", "failed"))
        self.assertEqual(steps.meta[-1], {"provider": LOCAL_OCR_PROVIDER})
