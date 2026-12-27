import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httplib2
from googleapiclient.errors import HttpError
from psycopg_pool import ConnectionPool

from enrichment.config import (
    EXTRACT_MAX_TOKENS,
    EXTRACT_MODEL,
    MISTRAL_OCR_COST_PER_PAGE,
)
from enrichment.db import apply_schema
from enrichment.native_text import extract_native_text
from enrichment.native_text_runner import read_native_text as child_read_native_text
from enrichment.pipeline import (
    open_sheet,
    process_row,
    row_error,
    row_failed,
    row_warned,
    select_rows,
    should_process,
)
from enrichment.steps import NoSteps, StepRecorder
from enrichment.store import save_extract, save_ocr_text
from tests.pdf_fixtures import make_pdf

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 4

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

LINK = "Complaint Link"
EXPERT = "expert-a"
URL = "https://example.com/complaint.pdf"
COST_PER_CALL = 0.01

NATIVE_BYTES = b"%PDF-1.7 " + b"x" * 2048
NATIVE_TEXT = "the word of " * 83 + "the "  # 1,000 chars over 2 pages, plain words, enough for no OCR
NATIVE_PAGES = 2

ONELINER_RULES = {
    "openers": ["I came across", "I stumbled upon"],
    "tail": "and wanted to connect about expert review.",
    "generic_issue": "the issues alleged",
    "generic_suits": ["other", "non_relevant_case"],
}

PROMPTS = {
    "expert": "{{pdf_text}} opener {{opener_number}}",
    "expert_version": "v1",
    "lookup_system": "look up the email",
    "lookup_user": "{{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
    "lookup_rule": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
    "fit_field": "expert_fit",
    "oneliner_rules": ONELINER_RULES,
}

EXTRACT_REPLY = {
    "attorneys": [
        {"first_name": "Ann", "last_name": "Lee", "email": "ann@example.com",
         "phone": "", "address": ""},
    ],
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "not_fit",
    "outreach_one_liner": "An opening line.",
}

STRONG_NO_EMAIL_REPLY = {
    "attorneys": [
        {"first_name": "Bo", "last_name": "Li", "email": None, "phone": "", "address": ""},
    ],
    "plaintiff_firm": "Ruiz LLP",
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "strong_fit",
    "outreach_one_liner": "An opening line.",
}

LOOKUP_FOUND = {"emails": ["bo@ruizlaw.com"]}


class FakeUsage:

    def __init__(self, cost: float):
        self.cost = cost


class FakeMessage:

    def __init__(self, content: str):
        self.content = content


class FakeChoice:

    def __init__(self, content: str, finish_reason: str | None = None):
        self.message = FakeMessage(content)
        if finish_reason is not None:
            self.finish_reason = finish_reason


class FakeResponse:

    def __init__(self, content: str, cost: float, provider: str, finish_reason: str | None = None):
        self.choices = [FakeChoice(content, finish_reason)]
        self.usage = FakeUsage(cost)
        self.provider = provider


class FakeCompletions:
    """An extract call asks for JSON mode, the email lookup does not, so one fake serves both."""

    def __init__(self, extract_reply: dict, lookup_reply: dict | None = None, cost: float = COST_PER_CALL,
                 finish_reason: str | None = None, extract_content: str | None = None):
        self.extract_reply = extract_reply
        self.lookup_reply = lookup_reply if lookup_reply is not None else {"emails": []}
        self.cost = cost
        self.finish_reason = finish_reason
        self.extract_content = extract_content
        self.calls = 0
        self.requests = []

    def create(self, **kwargs) -> FakeResponse:
        self.calls += 1
        self.requests.append(kwargs)
        if "response_format" in kwargs:
            content = self.extract_content
            if content is None:
                content = json.dumps(self.extract_reply)
            return FakeResponse(content, self.cost, "CoreWeave", self.finish_reason)
        return FakeResponse(json.dumps(self.lookup_reply), self.cost, "Perplexity", self.finish_reason)


class FakeOpenRouter:

    def __init__(self, extract_reply: dict = EXTRACT_REPLY, lookup_reply: dict | None = None,
                 cost: float = COST_PER_CALL, finish_reason: str | None = None,
                 extract_content: str | None = None):
        completion = FakeCompletions(extract_reply, lookup_reply, cost, finish_reason, extract_content)
        self.chat = SimpleNamespace(completions=completion)

    @property
    def calls(self) -> int:
        return self.chat.completions.calls


class RecordedSteps:
    """Stands in for StepRecorder, keeps every call in order."""

    last_failed = False

    def __init__(self):
        self.steps = []

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float, detail: str,
               meta: dict | None = None, reservation=None) -> None:
        self.steps.append({
            "step": step,
            "status": status,
            "started_at": started_at,
            "duration_ms": duration_ms,
            "cost": cost,
            "detail": detail,
            "meta": meta,
        })

    def names(self) -> list[str]:
        return [step["step"] for step in self.steps]

    def statuses(self) -> list[str]:
        return [step["status"] for step in self.steps]

    def details(self) -> list[str]:
        return [step["detail"] for step in self.steps]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestProcessRowSteps(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.steps = RecordedSteps()

        patchers = [
            patch("enrichment.pdf_text.download_pdf", side_effect=self.download_pdf),
            patch("enrichment.pdf_text.read_native_text", side_effect=self.read_native_text),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def download_pdf(self, url: str) -> tuple[bytes | None, str | None]:
        return (NATIVE_BYTES, None)

    def read_native_text(self, pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
        return (NATIVE_TEXT, NATIVE_PAGES, None, 0, 0)

    def row(self) -> dict:
        return {"row_index": 2, LINK: URL}

    def process(self, lookup_enabled: bool = False, openrouter: FakeOpenRouter | None = None,
                steps=None, prompts: dict | None = None) -> tuple[list[dict], float]:
        if openrouter is None:
            openrouter = FakeOpenRouter()
        if steps is None:
            steps = NoSteps()
        return process_row(self.pool, None, openrouter, prompts or PROMPTS, EXPERT, self.row(),
                           lookup_enabled, False, steps=steps)

    def clear_store(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM extracts")
            conn.execute("DELETE FROM ocr_texts")

    def test_native_row_records_cache_download_native_extract_in_order(self):
        output_rows, cost = self.process(steps=self.steps)

        self.assertEqual(self.steps.names(), ["cache", "download", "native_text", "extract"])
        self.assertEqual(self.steps.statuses(), ["skipped", "ok", "ok", "ok"])
        self.assertEqual(self.steps.details(), [
            "no saved answer", "2 KB", "2 pages, 1,000 chars", "not_fit, 1 attorneys",
        ])
        self.assertEqual(output_rows[0]["row_index"], 2)
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_step_duration_is_the_run_time_and_detail_shows_the_wait(self):
        def waited_native_text(pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
            return (NATIVE_TEXT, NATIVE_PAGES, None, 3200, 450)

        with patch("enrichment.pdf_text.read_native_text", side_effect=waited_native_text):
            self.process(steps=self.steps)

        native = self.steps.steps[2]
        self.assertEqual(native["step"], "native_text")
        self.assertEqual(native["duration_ms"], 450)
        self.assertEqual(native["detail"], "2 pages, 1,000 chars, waited 3.2 s")
        self.assertIsNotNone(native["started_at"])

    def test_timed_out_pdf_is_a_failed_row_and_never_reaches_ocr(self):
        def timed_out(pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
            return (None, 0, "timed out after 180 s", 0, 700)

        def must_not_ocr(client, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
            raise AssertionError("a timed out PDF must not be paid for OCR")

        with patch("enrichment.pdf_text.read_native_text", side_effect=timed_out), \
                patch("enrichment.pdf_text.ocr_pdf", side_effect=must_not_ocr):
            openrouter = FakeOpenRouter()
            output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        native = self.steps.steps[2]
        self.assertEqual(native["step"], "native_text")
        self.assertEqual(native["status"], "failed")
        self.assertEqual(native["duration_ms"], 700)
        self.assertEqual(native["detail"], "native: timed out after 180 s")
        self.assertEqual(output_rows[0]["download_error"], "native: timed out after 180 s")
        self.assertEqual(output_rows[0]["pdf_downloaded"], "TRUE")
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(cost, 0.0)

    def test_cut_off_reply_is_not_cached_and_its_cost_is_recorded(self):
        openrouter = FakeOpenRouter(extract_content='{"attorneys": [', finish_reason="length")

        output_rows, cost = self.process(openrouter=openrouter)

        self.assertEqual(
            output_rows[0]["extract_error"],
            f"llm: {EXTRACT_MODEL} stopped at the limit of {EXTRACT_MAX_TOKENS} tokens",
        )
        self.assertAlmostEqual(cost, COST_PER_CALL)
        with self.pool.connection() as conn:
            cached = conn.execute("SELECT count(*) FROM extracts").fetchone()[0]
        self.assertEqual(cached, 0)

    def test_output_is_unchanged_for_a_native_row(self):
        line = "the quick brown fox jumps over the lazy dog and keeps running"
        pdf_bytes = make_pdf([[line] * 20, [line] * 20])
        expected_text, expected_pages, expected_error = extract_native_text(pdf_bytes)
        self.assertIsNone(expected_error)
        self.assertEqual(expected_pages, 2)

        openrouter = FakeOpenRouter()
        with patch("enrichment.pdf_text.download_pdf", return_value=(pdf_bytes, None)), \
                patch("enrichment.pdf_text.read_native_text", side_effect=child_read_native_text):
            output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        prompt = openrouter.chat.completions.requests[0]["messages"][-1]["content"]
        prompt_text = expected_text.replace("\f", "\n")
        self.assertEqual(prompt, f"{prompt_text} opener 2")
        self.assertEqual(output_rows[0]["download_error"], "")
        self.assertEqual(output_rows[0]["pdf_downloaded"], "TRUE")
        self.assertEqual(output_rows[0]["ocr_used"], "FALSE")
        self.assertEqual(output_rows[0]["expert_fit"], "not_fit")
        self.assertEqual(output_rows[0]["attorney_email"], "ann@example.com")
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_process_row_without_text_source_is_unchanged(self):
        calls = []

        def fake_get_text(pool, mistral, row_index, url, steps=None, no_ocr=False, month=None):
            calls.append(url)
            return {"text": "GIVEN TEXT", "source": "native", "error": None, "cost": 0.0}

        with patch("enrichment.pipeline.get_text", side_effect=fake_get_text):
            output_rows, cost = self.process()

        self.assertEqual(calls, [URL])
        self.assertEqual(output_rows[0]["expert_fit"], "not_fit")
        self.assertEqual(output_rows[0]["attorney_email"], "ann@example.com")
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_scanned_row_records_ocr_with_its_cost(self):
        def short_native_text(pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
            return ("short", 1, None, 0, 0)

        def scan(client, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
            return ("scan text", 3, None)

        with patch("enrichment.pdf_text.read_native_text", side_effect=short_native_text), \
                patch("enrichment.pdf_text.ocr_pdf", side_effect=scan):
            _, cost = self.process(steps=self.steps)

        self.assertEqual(self.steps.names(), ["cache", "download", "native_text", "ocr", "extract"])
        ocr = self.steps.steps[3]
        self.assertEqual(ocr["status"], "ok")
        self.assertEqual(ocr["detail"], "3 pages, 9 chars")
        self.assertAlmostEqual(ocr["cost"], 3 * MISTRAL_OCR_COST_PER_PAGE)
        self.assertAlmostEqual(cost, 3 * MISTRAL_OCR_COST_PER_PAGE + COST_PER_CALL)

    def test_reused_ocr_text_is_skipped_and_free(self):
        saved, error = save_ocr_text(self.pool, URL, "stored scan text", 0.02)
        self.assertIsNone(error)
        self.assertTrue(saved)

        def must_not_download(client, url: str, steps=None, no_ocr: bool = False) -> dict:
            raise AssertionError("a saved OCR text must not be downloaded again")

        with patch("enrichment.pipeline.get_pdf_text", side_effect=must_not_download):
            _, cost = self.process(steps=self.steps)

        self.assertEqual(self.steps.names(), ["cache", "ocr", "extract"])
        ocr = self.steps.steps[1]
        self.assertEqual(ocr["status"], "skipped")
        self.assertEqual(ocr["detail"], "saved text reused")
        self.assertEqual(float(ocr["cost"]), 0.0)
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_saved_answer_records_only_the_cache_step(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": False,
            "extract": {"attorneys": [], "expert_fit": "not_fit"},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)

        _, cost = self.process(steps=self.steps)

        self.assertEqual(self.steps.names(), ["cache"])
        self.assertEqual(self.steps.statuses(), ["ok"])
        self.assertEqual(self.steps.details(), ["saved answer used"])
        self.assertEqual(cost, 0.0)

    def test_owed_lookup_on_a_saved_answer_is_recorded(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": True,
            "extract": {
                "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None}],
                "plaintiff_firm": "Ruiz LLP",
                "expert_fit": "strong_fit",
            },
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter(lookup_reply=LOOKUP_FOUND)

        _, cost = self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(self.steps.names(), ["cache", "email_lookup"])
        lookup = self.steps.steps[1]
        self.assertEqual(lookup["status"], "ok")
        self.assertEqual(lookup["detail"], "found, domain matches firm")
        self.assertAlmostEqual(lookup["cost"], COST_PER_CALL)
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_answer_without_fit_is_not_saved_and_not_looked_up(self):
        reply = {
            "attorneys": [
                {"first_name": "Bo", "last_name": "Li", "email": None, "phone": "", "address": ""},
            ],
            "case_name_short": "A v B",
            "outreach_one_liner": "An opening line.",
        }
        openrouter = FakeOpenRouter(extract_reply=reply, lookup_reply=LOOKUP_FOUND)

        output_rows, cost = self.process(lookup_enabled=True, openrouter=openrouter)

        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(output_rows[0]["extract_error"], "validate: expert_fit is missing")
        self.assertAlmostEqual(cost, COST_PER_CALL)
        with self.pool.connection() as conn:
            cached = conn.execute("SELECT count(*) FROM extracts").fetchone()[0]
        self.assertEqual(cached, 0)

    def test_saved_answer_without_fit_is_extracted_again_and_replaced(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": False,
            "extract": {"attorneys": [], "case_name_short": "Old case"},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter()

        output_rows, cost = self.process(openrouter=openrouter)

        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(output_rows[0]["case_name_short"], "A v B")
        self.assertEqual(output_rows[0]["expert_fit"], "not_fit")
        self.assertAlmostEqual(cost, COST_PER_CALL)
        with self.pool.connection() as conn:
            stored = conn.execute("SELECT extract FROM extracts WHERE url = %s", (URL,)).fetchone()[0]
        self.assertEqual(stored["expert_fit"], "not_fit")
        self.assertEqual(stored["case_name_short"], "A v B")

    def save_answer_with_a_lookup(self) -> None:
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": True,
            "extract": {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": "bo@earlier.com",
                                       "search_query": "Bo Li Ruiz LLP", "email_source": "lookup",
                                       "email_check": "no firm to compare"}],
                        "case_name_short": "Old case"},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)

    def test_extracting_again_keeps_the_earlier_lookup_and_pays_none(self):
        self.save_answer_with_a_lookup()
        openrouter = FakeOpenRouter(extract_reply=STRONG_NO_EMAIL_REPLY, lookup_reply=LOOKUP_FOUND)

        output_rows, cost = self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 1)
        self.assertNotIn("email_lookup", self.steps.names())
        self.assertAlmostEqual(cost, COST_PER_CALL)
        self.assertEqual(output_rows[0]["attorney_email"], "bo@earlier.com")
        self.assertEqual(output_rows[0]["email_source"], "lookup")
        self.assertEqual(output_rows[0]["expert_fit"], "strong_fit")
        with self.pool.connection() as conn:
            stored = conn.execute("SELECT extract FROM extracts WHERE url = %s", (URL,)).fetchone()[0]
        self.assertEqual(stored["attorneys"][0]["email"], "bo@earlier.com")
        self.assertEqual(stored["expert_fit"], "strong_fit")

    def test_extracting_again_keeps_the_earlier_email_on_a_not_fit_case(self):
        self.save_answer_with_a_lookup()
        reply = {**STRONG_NO_EMAIL_REPLY, "expert_fit": "not_fit"}
        openrouter = FakeOpenRouter(extract_reply=reply, lookup_reply=LOOKUP_FOUND)

        output_rows, cost = self.process(lookup_enabled=True, openrouter=openrouter)

        self.assertEqual(openrouter.calls, 1)
        self.assertAlmostEqual(cost, COST_PER_CALL)
        self.assertEqual(output_rows[0]["attorney_email"], "bo@earlier.com")
        self.assertEqual(output_rows[0]["expert_fit"], "not_fit")

    def test_saved_answer_of_an_expert_without_fit_field_is_still_used(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": False,
            "extract": {"attorneys": [], "case_name_short": "Old case"},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter()

        output_rows, cost = self.process(openrouter=openrouter, prompts={**PROMPTS, "fit_field": None},
                                         steps=self.steps)

        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(cost, 0.0)
        self.assertEqual(output_rows[0]["case_name_short"], "Old case")
        self.assertEqual(self.steps.names(), ["cache"])

    def test_formsite_link_records_a_failed_download(self):
        def not_found(url: str) -> tuple[bytes | None, str | None]:
            return (None, "404 Client Error: Not Found")

        with patch("enrichment.pdf_text.download_pdf", side_effect=not_found):
            openrouter = FakeOpenRouter()
            _, cost = self.process(openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.steps.names(), ["cache", "download"])
        failed = self.steps.steps[1]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["detail"], "download: 404 Client Error: Not Found")
        self.assertEqual(cost, 0.0)

    def test_failed_extract_records_its_cost(self):
        openrouter = FakeOpenRouter(extract_reply={"attorneys": "not a list"})

        _, cost = self.process(openrouter=openrouter, steps=self.steps)

        failed = self.steps.steps[-1]
        self.assertEqual(failed["step"], "extract")
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["detail"].startswith("validate:"))
        self.assertAlmostEqual(failed["cost"], COST_PER_CALL)
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_each_lookup_is_its_own_step(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": 0.0,
            "email_lookup": True,
            "extract": {
                "attorneys": [
                    {"first_name": "Bo", "last_name": "Li", "email": None},
                    {"first_name": "Cy", "last_name": "Wu", "email": None},
                ],
                "plaintiff_firm": "Ruiz LLP",
                "expert_fit": "strong_fit",
            },
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter(lookup_reply=LOOKUP_FOUND)

        _, cost = self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 2)
        self.assertEqual(self.steps.names(), ["cache", "email_lookup", "email_lookup"])
        for lookup in self.steps.steps[1:]:
            self.assertAlmostEqual(lookup["cost"], COST_PER_CALL)
        self.assertAlmostEqual(cost, 2 * COST_PER_CALL)

    def test_ai_steps_carry_who_answered(self):
        # Through process_row: the recorder alone cannot tell whether the pipeline hands it the meta
        reply = {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None}],
                 "plaintiff_firm": "Ruiz LLP", "expert_fit": "strong_fit",
                 "outreach_one_liner": "An opening line that is long enough."}
        openrouter = FakeOpenRouter(extract_reply=reply, lookup_reply=LOOKUP_FOUND)

        self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        answered = {}
        for step in self.steps.steps:
            answered.setdefault(step["step"], set()).add((step["meta"] or {}).get("provider", ""))
        self.assertEqual(answered["extract"], {"CoreWeave"})
        self.assertEqual(answered["email_lookup"], {"Perplexity"})
        self.assertEqual(answered["download"], {""})

    def test_failed_ai_steps_carry_who_answered(self):
        openrouter = FakeOpenRouter(extract_content="", finish_reason="length")

        self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        extract = [step for step in self.steps.steps if step["step"] == "extract"]
        self.assertEqual(extract[0]["status"], "failed")
        self.assertEqual(extract[0]["meta"]["provider"], "CoreWeave")

    def test_step_costs_add_up_to_the_job_cost(self):
        openrouter = FakeOpenRouter(extract_reply=STRONG_NO_EMAIL_REPLY, lookup_reply=LOOKUP_FOUND)

        _, cost = self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 2)
        recorded = sum(step["cost"] for step in self.steps.steps)
        self.assertAlmostEqual(recorded, cost)
        self.assertAlmostEqual(cost, 2 * COST_PER_CALL)

    def test_no_step_detail_holds_a_name_or_email(self):
        reply = {
            "attorneys": [
                {"first_name": "Zelda", "last_name": "Quill",
                 "email": "zelda.quill@madeupfirm.example", "phone": "", "address": ""},
                {"first_name": "Bodhi", "last_name": "Lindqvist", "email": None, "phone": "", "address": ""},
            ],
            "plaintiff_firm": "Madeupfirm LLP",
            "case_name_short": "Quorra v Vexley",
            "summary": "A short summary.",
            "expert_fit": "strong_fit",
            "outreach_one_liner": "An opening line.",
        }
        openrouter = FakeOpenRouter(extract_reply=reply, lookup_reply={"emails": ["bodhi@madeupfirm.example"]})

        self.process(lookup_enabled=True, openrouter=openrouter, steps=self.steps)

        details = "\n".join(self.steps.details())
        self.assertIn("found", details)
        for secret in ("Zelda", "Quill", "zelda", "Bodhi", "Lindqvist", "Quorra", "Vexley",
                       "madeupfirm", "Madeupfirm", "@example"):
            self.assertNotIn(secret, details)

    def test_output_rows_are_identical_with_and_without_recording(self):
        recorded_rows, recorded_cost = self.process(steps=self.steps)
        self.clear_store()

        plain_rows, plain_cost = self.process()

        self.assertEqual(recorded_rows, plain_rows)
        self.assertAlmostEqual(recorded_cost, plain_cost)

    def test_output_rows_are_unchanged(self):
        recorded_rows, recorded_cost = self.process(steps=self.steps)
        self.clear_store()

        plain_rows, plain_cost = self.process()

        self.assertEqual(recorded_rows, plain_rows)
        self.assertAlmostEqual(recorded_cost, plain_cost)
        for key in recorded_rows[0]:
            self.assertNotIn("provider", key)
            self.assertNotIn("token", key)

    def test_recording_failure_does_not_change_the_row(self):
        # A recorder whose writes hit a run that does not exist: every insert fails and is swallowed.
        failing = StepRecorder(self.pool, 999999, 999999, 1)
        with self.assertLogs(level="WARNING"):
            failing_rows, failing_cost = self.process(steps=failing)
        self.clear_store()

        plain_rows, plain_cost = self.process()

        self.assertEqual(failing_rows, plain_rows)
        self.assertAlmostEqual(failing_cost, plain_cost)


class TestRowError(unittest.TestCase):

    def test_row_error_returns_the_download_error(self):
        rows = [{"download_error": "download: 404", "extract_error": ""}]

        self.assertEqual(row_error(rows), "download: 404")

    def test_row_error_returns_the_extract_error(self):
        rows = [{"download_error": "", "extract_error": "llm: timeout"}]

        self.assertEqual(row_error(rows), "llm: timeout")

    def test_row_error_is_none_when_only_a_warning_is_set(self):
        rows = [{"download_error": "", "extract_error": "", "extract_warning": "blank one-liner"}]

        self.assertIsNone(row_error(rows))



def row(index, link):
    return {"row_index": index, LINK: link}


class FailingSheetService:
    """A Sheets service that cannot open any sheet: Google always answers with this status."""

    def __init__(self, status: int):
        self.status = status

    def spreadsheets(self) -> "FailingSheetService":
        return self

    def get(self, spreadsheetId: str, fields: str) -> "FailingSheetService":
        return self

    def execute(self) -> dict:
        raise HttpError(resp=httplib2.Response({"status": self.status}), content=b'{"error": {"message": "boom"}}')


class TestOpenSheetErrors(unittest.TestCase):

    LINK = "https://docs.google.com/spreadsheets/d/fake-id/edit?gid=1"

    def open_error(self, status: int) -> str:
        with patch("enrichment.sheets_retry.time.sleep"), \
                patch("enrichment.pipeline.get_service_account_email", return_value=("app@example.com", None)):
            opened, error = open_sheet(FailingSheetService(status), self.LINK, None)
        self.assertIsNone(opened)
        self.assertTrue(error.startswith("cannot open the sheet"))
        self.assertIn(str(status), error)
        return error

    def test_refused_sheet_asks_if_it_is_shared(self):
        self.assertIn("Is it shared with app@example.com?", self.open_error(403))

    def test_other_failures_do_not_blame_sharing(self):
        # A 503 once sent the reader looking for a sharing problem that did not exist.
        for status in (404, 429, 500, 503):
            with self.subTest(status=status):
                self.assertNotIn("shared", self.open_error(status))


class TestShouldProcess(unittest.TestCase):

    def test_row_with_a_link_is_processed(self):
        self.assertTrue(should_process(row(2, "https://pdfserver.amlaw.com/a.pdf"), LINK))

    def test_blank_link_is_skipped(self):
        self.assertFalse(should_process(row(2, "  "), LINK))

    def test_text_that_is_not_a_link_is_skipped(self):
        self.assertFalse(should_process(row(2, "Read Complaint"), LINK))

    def test_row_without_the_link_column_is_skipped(self):
        self.assertFalse(should_process({"row_index": 2}, LINK))


class TestSelectRows(unittest.TestCase):

    def rows(self):
        return [row(2, "https://a"), row(3, ""), row(4, "https://b"), row(5, "https://c")]

    def test_all_linked_rows_are_selected_by_default(self):
        selected = select_rows(self.rows(), LINK, 2, None)
        self.assertEqual([r["row_index"] for r in selected], [2, 4, 5])

    def test_rows_before_start_row_are_left_out(self):
        selected = select_rows(self.rows(), LINK, 4, None)
        self.assertEqual([r["row_index"] for r in selected], [4, 5])

    def test_limit_counts_only_rows_that_will_be_processed(self):
        selected = select_rows(self.rows(), LINK, 2, 2)
        self.assertEqual([r["row_index"] for r in selected], [2, 4])


class TestRowFailed(unittest.TestCase):

    def test_row_with_download_error_failed(self):
        self.assertTrue(row_failed([{"download_error": "download: 404", "extract_error": ""}]))

    def test_row_with_extract_error_failed(self):
        self.assertTrue(row_failed([{"download_error": "", "extract_error": "llm: timeout"}]))

    def test_row_without_errors_did_not_fail(self):
        self.assertFalse(row_failed([{"download_error": "", "extract_error": ""}]))


class TestRowWarned(unittest.TestCase):

    def test_row_with_extract_warning_is_counted(self):
        self.assertTrue(row_warned([{"extract_warning": "outreach_one_liner is blank"}]))

    def test_row_without_warning_is_not_counted(self):
        self.assertFalse(row_warned([{"extract_warning": ""}]))

    def test_failed_row_without_the_column_is_not_counted(self):
        self.assertFalse(row_warned([{"download_error": "download: 404"}]))


NO_OCR_ERROR = "ocr: scan not read (--claims-filter)"


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestProcessRowNoOcr(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.steps = RecordedSteps()
        self.scanned = False
        self.native_error = None

        patchers = [
            patch("enrichment.pdf_text.download_pdf", side_effect=self.download_pdf),
            patch("enrichment.pdf_text.read_native_text", side_effect=self.read_native_text),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def download_pdf(self, url: str) -> tuple[bytes | None, str | None]:
        return (NATIVE_BYTES, None)

    def read_native_text(self, pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
        if self.scanned:
            return ("short", 1, None, 0, 0)
        if self.native_error:
            return (None, 0, self.native_error, 0, 0)
        return (NATIVE_TEXT, NATIVE_PAGES, None, 0, 0)

    def row(self) -> dict:
        return {"row_index": 2, LINK: URL}

    def process(self, no_ocr: bool = True, lookup_enabled: bool = False,
                openrouter: FakeOpenRouter | None = None, steps=None,
                prompts: dict | None = None) -> tuple[list[dict], float]:
        if openrouter is None:
            openrouter = FakeOpenRouter()
        if steps is None:
            steps = NoSteps()
        return process_row(self.pool, None, openrouter, prompts or PROMPTS, EXPERT, self.row(),
                           lookup_enabled, False, steps=steps, no_ocr=no_ocr)

    def test_a_scan_makes_no_mistral_call_no_extract_call_and_one_failed_row(self):
        self.scanned = True
        openrouter = FakeOpenRouter()

        def must_not_ocr(client, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
            raise AssertionError("a native text only row must not pay for OCR")

        with patch("enrichment.pdf_text.ocr_pdf", side_effect=must_not_ocr):
            output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(cost, 0.0)
        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["download_error"], NO_OCR_ERROR)
        self.assertEqual(output_rows[0]["pdf_downloaded"], "TRUE")
        self.assertEqual(output_rows[0]["ocr_used"], "FALSE")
        self.assertEqual(self.steps.names(), ["cache", "download", "native_text", "ocr"])
        self.assertEqual(self.steps.statuses(), ["skipped", "ok", "ok", "skipped"])
        self.assertEqual(self.steps.details()[-1], "scan not read")

    def test_a_native_pdf_is_read_as_today(self):
        openrouter = FakeOpenRouter()

        output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(output_rows[0]["download_error"], "")
        self.assertEqual(output_rows[0]["expert_fit"], "not_fit")
        self.assertAlmostEqual(cost, COST_PER_CALL)
        self.assertEqual(self.steps.names(), ["cache", "download", "native_text", "extract"])

    def test_a_timeout_is_still_the_native_error_and_never_scan_not_read(self):
        self.native_error = "timed out after 300 s"

        output_rows, cost = self.process(steps=self.steps)

        self.assertEqual(output_rows[0]["download_error"], "native: timed out after 300 s")
        self.assertEqual(cost, 0.0)
        self.assertNotEqual(output_rows[0]["download_error"], NO_OCR_ERROR)

    def test_a_stored_ocr_text_is_free_and_used_with_no_ocr(self):
        saved, error = save_ocr_text(self.pool, URL, "stored scan text", 0.02)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter()

        _output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 1)
        self.assertEqual(self.steps.names(), ["cache", "ocr", "extract"])
        self.assertEqual(self.steps.details()[1], "saved text reused")
        self.assertAlmostEqual(cost, COST_PER_CALL)

    def test_a_saved_answer_is_used_with_no_ocr(self):
        entry = {
            "url": URL,
            "expert": EXPERT,
            "prompt_version": "v1",
            "source": "native",
            "cost": COST_PER_CALL,
            "email_lookup": False,
            "extract": {"attorneys": [], "expert_fit": "not_fit"},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        openrouter = FakeOpenRouter()

        _output_rows, cost = self.process(openrouter=openrouter, steps=self.steps)

        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(cost, 0.0)
        self.assertEqual(self.steps.names(), ["cache"])

    def test_process_row_hands_no_ocr_to_get_text(self):
        seen = []

        def fake_get_text(pool, mistral, row_index, url, steps=None, no_ocr=False, month=None):
            seen.append(no_ocr)
            return {"text": "GIVEN TEXT", "source": "native", "error": None, "cost": 0.0}

        with patch("enrichment.pipeline.get_text", side_effect=fake_get_text):
            self.process(no_ocr=True)

        self.assertEqual(seen, [True])
