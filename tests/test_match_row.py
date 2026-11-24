import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import JEV_MODEL, MATCH_FULL_PROMPTS, READER_MAX_TOKENS
from enrichment.db import apply_schema
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.export import build_table
from enrichment.format_output import MATCH_COLUMNS, default_columns
from enrichment.jev_match import JevEngine, load_jev_question
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_job, run_output
from enrichment.match_row import (
    TextOnce,
    add_match_columns,
    process_match_row,
    reading_rows,
)
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.steps import NoSteps, StepRecorder, now_utc
from enrichment.store import save_extract, save_match, save_reading

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 3

DROP_TABLES = (
    "DROP TABLE IF EXISTS readings, tool_costs, match_checks, matches, job_steps, jobs, runs, "
    "ocr_texts, extracts CASCADE"
)

LINK = "Complaint Link"
URL = "https://example.com/complaint.pdf"

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"
APART_EXPERT = "expert-apart"

READ_COST = 0.003
MATCH_COST = 0.002
EXTRACT_COST = 0.01
LOOKUP_COST = 0.01

SECRET_SUMMARY = (
    "SECRET the plaintiff sues a clinic over a missed diagnosis and a premature discharge. "
    "The complaint says the patient returned the next day in distress and that the staff "
    "did not act on the warning signs. It asks for damages for the injury and names the "
    "treating doctor and the clinic as defendants."
)

READING = {
    "case_name_short": "A v B",
    "plaintiff_firm": "Ruiz LLP",
    "claim_amount": "500000",
    "summary": SECRET_SUMMARY,
    "attorneys": [
        {"first_name": "Ana", "last_name": "Ruiz", "email": "ana@example-firm.test",
         "phone": None, "address": None, "firm": "Ruiz Law", "side": "plaintiff"},
        {"first_name": "Dee", "last_name": "Okafor", "email": None,
         "phone": None, "address": None, "firm": "Okafor Law", "side": "defendant"},
    ],
}

READING_WITHOUT_ATTORNEYS = {**READING, "attorneys": []}

EXTRACT_REPLY = {
    "attorneys": [
        {"first_name": "Bo", "last_name": "Li", "email": "bo@example.com", "phone": "", "address": ""},
    ],
    "case_name_short": "A v B",
    "summary": "Expert summary.",
    "expert_fit": "strong_fit",
    "outreach_one_liner": "An opening line.",
}

EXTRACT_WITHOUT_EMAIL = {
    **EXTRACT_REPLY,
    "attorneys": [
        {"first_name": "Bo", "last_name": "Li", "email": None, "phone": "", "address": ""},
    ],
}

ONELINER_RULES = {
    "openers": ["I came across", "I stumbled upon"],
    "tail": "and wanted to connect about expert review.",
    "generic_issue": "the issues alleged",
    "generic_suits": ["other", "non_relevant_case"],
}

LOOKUP_RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}

PREDICTIONS = [
    {"expert": EXPERT_A, "fit": "strong_fit", "confidence": 92, "reason": "", "apart": False},
    {"expert": EXPERT_B, "fit": "possible_fit", "confidence": 81, "reason": "", "apart": False},
]

SCORES = {
    EXPERT_A: [0.1, 0.2, 0.7],
    EXPERT_B: [0.3, 0.5, 0.2],
}

READER = {"template": "READ THIS AND ANSWER {{pdf_text}}", "version": reader_version("READ THIS AND ANSWER {{pdf_text}}")}


def prompts_for(expert: str) -> dict:
    return {
        "expert": f"EXPERT {expert} {{{{pdf_text}}}}",
        "expert_version": "pv1",
        "lookup_system": "look up the email",
        "lookup_user": "{{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
        "lookup_rule": LOOKUP_RULE,
        "fit_field": "expert_fit",
        "oneliner_rules": ONELINER_RULES,
    }


PROMPTS_BY_EXPERT = {
    expert: prompts_for(expert)
    for expert in (EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, APART_EXPERT)
}


def reading_entry(reading: dict | None = None, cost: float = READ_COST) -> dict:
    return {
        "url": URL,
        "version": READER["version"],
        "reading": READING if reading is None else reading,
        "cost": cost,
        "provider": "CoreWeave",
        "tokens_in": 11000,
        "tokens_out": 900,
        "tokens_reasoning": 120,
        "seconds": 4.0,
        "source": "native",
    }


def match_entry(matches: list[dict], scores: dict | None = None, cost: float = MATCH_COST) -> dict:
    return {
        "url": URL,
        "version": "jev-v1",
        "matches": matches,
        "dropped": {},
        "cost": cost,
        "provider": "TypeSafe",
        "tokens_in": 476,
        "tokens_out": 70,
        "tokens_reasoning": 0,
        "seconds": 1.0,
        "raw": {"scores": SCORES if scores is None else scores, "unknown": []},
    }


class FakeCompletions:
    """Serves the reader, the expert prompts and the email lookup, and remembers each call."""

    def __init__(self, reading_reply: dict | None = None, reading_content: str | None = None,
                 extract_replies: dict | None = None, default_extract: dict | None = None,
                 lookup_reply: dict | None = None, lookup_content: str | None = None,
                 read_cost: float = READ_COST, extract_cost: float = EXTRACT_COST,
                 lookup_cost: float = LOOKUP_COST):
        self.reading_content = reading_content
        if self.reading_content is None:
            self.reading_content = json.dumps(READING if reading_reply is None else reading_reply)
        self.extract_replies = extract_replies or {}
        self.default_extract = default_extract if default_extract is not None else EXTRACT_REPLY
        self.lookup_content = lookup_content
        if self.lookup_content is None:
            self.lookup_content = json.dumps({"emails": ["bo@ruizlaw.com"]} if lookup_reply is None else lookup_reply)
        self.read_cost = read_cost
        self.extract_cost = extract_cost
        self.lookup_cost = lookup_cost
        self.requests = []
        self.reader_calls = 0
        self.extract_calls = 0
        self.lookup_calls = 0
        self.extract_prompts = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if kwargs.get("max_tokens") == READER_MAX_TOKENS:
            self.reader_calls += 1
            return self.response(self.reading_content, self.read_cost, "CoreWeave")

        if "response_format" in kwargs:
            self.extract_calls += 1
            content = kwargs["messages"][0]["content"]
            self.extract_prompts.append(content)
            for marker, reply in self.extract_replies.items():
                if marker in content:
                    return self.response(json.dumps(reply), self.extract_cost, "CoreWeave")
            return self.response(json.dumps(self.default_extract), self.extract_cost, "CoreWeave")

        self.lookup_calls += 1
        return self.response(self.lookup_content, self.lookup_cost, "Perplexity")

    def response(self, content: str, cost: float, provider: str) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(
                cost=cost,
                prompt_tokens=10,
                completion_tokens=20,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            ),
            provider=provider,
        )


class FakeOpenRouter:

    def __init__(self, **kwargs):
        self.chat = SimpleNamespace(completions=FakeCompletions(**kwargs))

    @property
    def completions(self) -> FakeCompletions:
        return self.chat.completions


class FakeEngine:
    """The Jev engine's interface with a fixed answer, so no decision call is made."""

    name = "jev"
    estimated_cost = MATCH_COST

    def __init__(self, predictions: list[dict] | None = None, scores: dict | None = None,
                 cost: float = MATCH_COST, error: str | None = None, version: str = "jev-v1"):
        self.predictions_list = PREDICTIONS if predictions is None else predictions
        self.scores = SCORES if scores is None else scores
        self.cost = cost
        self.error = error
        self.version = version
        self.unknown_list = []
        self.dropped = {}
        self.asked = []

    def ask(self, case: dict) -> tuple[list[dict] | None, float, dict, str | None]:
        self.asked.append(case)
        meta = {
            "provider": "TypeSafe",
            "tokens_in": 476,
            "tokens_out": 70,
            "tokens_reasoning": 0,
            "dropped": self.dropped,
            "raw": {"scores": self.scores, "unknown": self.unknown_list},
        }
        if self.error:
            del meta["raw"], meta["dropped"]
            return None, self.cost, meta, self.error
        return list(self.predictions_list), self.cost, meta, None

    def predictions(self, entry: dict) -> list[dict]:
        return list(self.predictions_list)


class RecordedSteps:
    """Stands in for StepRecorder, keeps every call in order."""

    def __init__(self):
        self.steps = []

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float, detail: str,
               meta: dict | None = None) -> None:
        self.steps.append({
            "step": step, "status": status, "started_at": started_at, "duration_ms": duration_ms,
            "cost": cost, "detail": detail, "meta": meta,
        })

    def names(self) -> list[str]:
        return [step["step"] for step in self.steps]

    def details(self) -> list[str]:
        return [step["detail"] for step in self.steps]

    def of(self, name: str) -> list[dict]:
        return [step for step in self.steps if step["step"] == name]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class MatchRowTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        self.mistral = SimpleNamespace()
        self.text_calls = []
        self.text_args = []
        self.record_text_step = False
        self.link = URL
        self.text_reply = {"text": "COMPLAINT TEXT", "source": "native", "error": None, "cost": 0.0}
        patcher = patch("enrichment.match_row.get_text", side_effect=self.fake_text)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_text(self, pool, mistral, row_index, url, steps=None):
        self.text_calls.append(url)
        self.text_args.append((pool, mistral, row_index, url))
        if self.record_text_step and steps is not None:
            steps.record("native_text", "ok", now_utc(), 0, 0.0, "fake text")
        return dict(self.text_reply)

    def row(self) -> dict:
        return {"row_index": 1, LINK: self.link}

    def client(self, **kwargs) -> FakeOpenRouter:
        kwargs.setdefault("reading_reply", READING)
        return FakeOpenRouter(**kwargs)

    def process(self, engine=None, prompts=None, openrouter=None, lookup_enabled=True, steps=None,
                redo_changed=False):
        if engine is None:
            engine = FakeEngine()
        if openrouter is None:
            openrouter = self.client()
        if steps is None:
            steps = NoSteps()
        return process_match_row(self.pool, self.mistral, openrouter, engine, READER,
                                 prompts or PROMPTS_BY_EXPERT, self.row(), lookup_enabled,
                                 redo_changed, steps=steps)

    def rows_of(self, sql: str, params: tuple = ()) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()


class TestTextOnce(MatchRowTestCase):

    def test_ocr_cost_is_counted_once(self):
        self.text_reply = {"text": "SCAN TEXT", "source": "ocr", "error": None, "cost": 0.02}
        text_source = TextOnce(self.pool, None, 1, URL)

        first = text_source()
        second = text_source()

        self.assertEqual(first["cost"], 0.02)
        self.assertEqual(second["cost"], 0.0)
        self.assertEqual(second["text"], "SCAN TEXT")
        self.assertEqual(self.text_calls, [URL])

    def test_failed_text_is_not_tried_again_in_the_row(self):
        self.text_reply = {"text": "", "source": "", "error": "download: boom", "cost": 0.0}
        text_source = TextOnce(self.pool, None, 1, URL)

        first = text_source()
        second = text_source()

        self.assertEqual(first["error"], "download: boom")
        self.assertEqual(second["error"], "download: boom")
        self.assertEqual(len(self.text_calls), 1)


class TestProcessMatchRow(MatchRowTestCase):

    def test_text_is_read_once_for_all_experts(self):
        openrouter = self.client()

        output_rows, _cost = self.process(openrouter=openrouter)

        self.assertEqual(len(self.text_calls), 1)
        self.assertEqual(self.text_args, [(self.pool, self.mistral, 1, URL)])
        self.assertEqual(openrouter.completions.reader_calls, 1)
        self.assertEqual(openrouter.completions.extract_calls, 2)
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B])

    def test_text_step_is_recorded_once(self):
        self.record_text_step = True
        steps = RecordedSteps()

        self.process(steps=steps)

        self.assertEqual([step["step"] for step in steps.steps].count("native_text"), 1)

    def test_best_three_and_the_apart_expert_are_asked_in_order(self):
        predictions = [
            {"expert": EXPERT_B, "fit": "strong_fit", "confidence": 92, "reason": "", "apart": False},
            {"expert": EXPERT_A, "fit": "possible_fit", "confidence": 81, "reason": "", "apart": False},
            {"expert": EXPERT_C, "fit": "possible_fit", "confidence": 75, "reason": "", "apart": False},
            {"expert": APART_EXPERT, "fit": "possible_fit", "confidence": 60, "reason": "", "apart": True},
        ]

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions))

        self.assertEqual([row["expert"] for row in output_rows],
                         [EXPERT_B, EXPERT_A, EXPERT_C, APART_EXPERT])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2, 3, "apart"])
        self.assertEqual([row["match_fit"] for row in output_rows],
                         ["strong_fit", "possible_fit", "possible_fit", "possible_fit"])
        self.assertEqual([row["match_percent"] for row in output_rows], [92, 81, 75, 60])

    def test_fourth_ranked_expert_is_not_asked_but_is_named(self):
        predictions = [
            {"expert": expert, "fit": "possible_fit", "confidence": percent, "reason": "", "apart": False}
            for expert, percent in ((EXPERT_A, 92), (EXPERT_B, 81), (EXPERT_C, 75), (EXPERT_D, 60))
        ]
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions), openrouter=openrouter)

        self.assertEqual(openrouter.completions.extract_calls, 3)
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B, EXPERT_C])
        self.assertIn(f"{EXPERT_D} 60", output_rows[0]["matched_experts"])

    def test_spaces_around_the_link_are_removed(self):
        self.link = f"  {URL} "

        self.process()

        self.assertEqual(self.text_calls, [URL])
        self.assertEqual(self.rows_of("SELECT url FROM readings"), [(URL,)])

    def test_owed_lookup_of_a_saved_answer_uses_the_known_email(self):
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry(PREDICTIONS))
        for expert in (EXPERT_A, EXPERT_B):
            save_extract(self.pool, {
                "url": URL, "expert": expert, "prompt_version": "pv1", "source": "native",
                "cost": 0.01, "email_lookup": False, "extract": EXTRACT_WITHOUT_EMAIL,
            })
        openrouter = self.client()

        output_rows, cost = self.process(openrouter=openrouter)

        self.assertEqual(openrouter.completions.lookup_calls, 1)
        self.assertAlmostEqual(cost, LOOKUP_COST)
        self.assertEqual([row["attorney_email"] for row in output_rows], ["bo@ruizlaw.com"] * 2)

    def test_reading_and_match_are_stored_with_who_answered_and_what_it_cost(self):
        self.text_reply = {"text": "SCAN TEXT", "source": "ocr", "error": None, "cost": 0.0}
        engine = FakeEngine()
        engine.dropped = {"unknown_expert": 2}

        self.process(engine=engine)

        reading = self.rows_of("SELECT cost, provider, tokens_in, tokens_out, source FROM readings")[0]
        match = self.rows_of("SELECT cost, provider, tokens_in, tokens_out, dropped FROM matches")[0]
        self.assertEqual((float(reading[0]), *reading[1:]), (READ_COST, "CoreWeave", 10, 20, "ocr"))
        self.assertEqual((float(match[0]), *match[1:]),
                         (MATCH_COST, "TypeSafe", 476, 70, {"unknown_expert": 2}))

    def test_steps_carry_who_answered(self):
        steps = RecordedSteps()

        self.process(steps=steps)

        self.assertEqual(steps.of("read")[0]["meta"]["provider"], "CoreWeave")
        self.assertEqual(steps.of("match")[0]["meta"]["provider"], "TypeSafe")
        for step in steps.of("extract"):
            self.assertEqual(step["meta"]["provider"], "CoreWeave")

    def test_failed_reading_and_failed_match_record_what_they_cost(self):
        steps = RecordedSteps()
        self.process(openrouter=self.client(reading_reply={"summary": "too short", "attorneys": []}), steps=steps)
        self.assertEqual([(step["step"], step["status"], step["cost"]) for step in steps.steps],
                         [("read", "failed", READ_COST)])
        self.assertEqual(steps.steps[0]["meta"]["provider"], "CoreWeave")

        steps = RecordedSteps()
        self.process(engine=FakeEngine(error="jev: no usable expert"), steps=steps)
        failed = steps.of("match")[0]
        self.assertEqual((failed["status"], failed["cost"]), ("failed", MATCH_COST))
        self.assertEqual(failed["meta"]["provider"], "TypeSafe")

    def test_saved_reading_and_match_cost_nothing(self):
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry(PREDICTIONS))
        steps = RecordedSteps()
        openrouter = self.client()
        engine = FakeEngine()

        _output_rows, cost = self.process(engine=engine, openrouter=openrouter, steps=steps)

        self.assertEqual(engine.asked, [])
        self.assertEqual(openrouter.completions.reader_calls, 0)
        self.assertEqual(self.text_calls, [URL])
        self.assertAlmostEqual(cost, 2 * EXTRACT_COST)
        self.assertEqual(steps.of("read")[0]["status"], "skipped")
        self.assertEqual(steps.of("read")[0]["detail"], "saved reading used")
        self.assertEqual(steps.of("match")[0]["status"], "skipped")
        self.assertEqual(steps.of("match")[0]["detail"], "saved match used")

    def test_saved_answers_cost_nothing(self):
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry(PREDICTIONS))
        for expert in (EXPERT_A, EXPERT_B):
            save_extract(self.pool, {
                "url": URL, "expert": expert, "prompt_version": "pv1", "source": "native",
                "cost": 0.01, "email_lookup": True, "extract": EXTRACT_REPLY,
            })
        openrouter = self.client()

        output_rows, cost = self.process(openrouter=openrouter)

        self.assertEqual(cost, 0.0)
        self.assertEqual(openrouter.completions.reader_calls, 0)
        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(self.text_calls, [])
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B])

    def test_second_run_of_the_same_complaint_is_free(self):
        openrouter = self.client()

        self.process(openrouter=openrouter)
        first_calls = len(openrouter.completions.requests)
        _output_rows, second_cost = self.process(openrouter=openrouter)

        self.assertGreater(first_calls, 0)
        self.assertEqual(second_cost, 0.0)
        self.assertEqual(len(openrouter.completions.requests), first_calls)

    def test_failed_text_gives_one_error_row(self):
        self.text_reply = {"text": "", "source": "", "error": "download: boom", "cost": 0.0}
        engine = FakeEngine()

        output_rows, cost = self.process(engine=engine)

        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["download_error"], "download: boom")
        self.assertEqual(output_rows[0]["extract_error"], "")
        self.assertEqual(engine.asked, [])
        self.assertEqual(cost, 0.0)

    def test_failed_reading_gives_one_error_row_and_is_not_stored(self):
        openrouter = self.client(reading_reply={"summary": "too short", "attorneys": []})

        output_rows, cost = self.process(openrouter=openrouter)

        self.assertEqual(len(output_rows), 1)
        self.assertTrue(output_rows[0]["extract_error"].startswith("reader:"))
        self.assertEqual(self.rows_of("SELECT url FROM readings"), [])
        self.assertAlmostEqual(cost, READ_COST)

    def test_failed_match_keeps_the_reading(self):
        entry = reading_entry()
        entry["source"] = "ocr"
        save_reading(self.pool, entry)
        engine = FakeEngine(error="jev: no usable expert")

        output_rows, cost = self.process(engine=engine)

        self.assertEqual(len(output_rows), 2)
        self.assertEqual([row["ocr_used"] for row in output_rows], ["TRUE", "TRUE"])
        for output_row in output_rows:
            self.assertEqual(output_row["extract_error"], "match: jev: no usable expert")
            self.assertEqual(output_row["match_rank"], "")
            self.assertEqual(output_row["match_percent"], "")
            self.assertEqual(output_row["matched_experts"], "")
            self.assertEqual(output_row["expert"], "")
            self.assertEqual(output_row["reader_summary"], SECRET_SUMMARY)
        self.assertEqual(self.rows_of("SELECT count(*) FROM extracts")[0][0], 0)
        self.assertAlmostEqual(cost, MATCH_COST)

    def test_one_failed_expert_keeps_the_others(self):
        openrouter = self.client(extract_replies={
            f"EXPERT {EXPERT_A}": {"no_attorneys": True},
            f"EXPERT {EXPERT_B}": EXTRACT_REPLY,
        })

        output_rows, _cost = self.process(openrouter=openrouter)

        self.assertEqual(len(output_rows), 2)
        self.assertTrue(output_rows[0]["extract_error"].startswith("validate:"))
        self.assertEqual(output_rows[0]["expert"], EXPERT_A)
        self.assertEqual(output_rows[1]["expert"], EXPERT_B)
        self.assertEqual(output_rows[1]["extract_error"], "")
        self.assertEqual(output_rows[1]["attorney_last_name"], "Li")

    def test_nobody_fits_gives_the_readings_attorneys(self):
        scores = {EXPERT_A: [0.6, 0.1, 0.1], EXPERT_B: [0.5, 0.05, 0.05]}
        engine = FakeEngine(predictions=[], scores=scores)
        self.text_reply = {"text": "SCAN TEXT", "source": "ocr", "error": None, "cost": 0.0}

        output_rows, _cost = self.process(engine=engine)

        self.assertEqual(len(output_rows), 2)
        self.assertEqual([row["expert"] for row in output_rows], ["", ""])
        self.assertEqual([row["match_rank"] for row in output_rows], ["none", "none"])
        self.assertEqual([row["ocr_used"] for row in output_rows], ["TRUE", "TRUE"])
        self.assertEqual([row["match_percent"] for row in output_rows], [20, 20])
        self.assertEqual([row["matched_experts"] for row in output_rows],
                         [f"{EXPERT_A} 20", f"{EXPERT_A} 20"])
        self.assertEqual(output_rows[0]["attorney_first_name"], "Ana")
        self.assertEqual(output_rows[0]["attorney_last_name"], "Ruiz")
        self.assertEqual(output_rows[0]["attorney_side"], "plaintiff")
        self.assertEqual(output_rows[1]["attorney_first_name"], "Dee")
        self.assertEqual(output_rows[1]["attorney_side"], "defendant")
        self.assertEqual(output_rows[0]["plaintiff_firm"], "Ruiz LLP")
        self.assertEqual(output_rows[0]["case_name_short"], "A v B")
        self.assertEqual(output_rows[0]["claim_amount"], "500000")
        self.assertEqual(output_rows[0]["summary"], SECRET_SUMMARY)

    def test_nobody_fits_without_attorneys_gives_one_row(self):
        openrouter = self.client(reading_reply=READING_WITHOUT_ATTORNEYS)

        output_rows, _cost = self.process(engine=FakeEngine(predictions=[]),
                                          openrouter=openrouter)

        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["match_rank"], "none")
        self.assertEqual(output_rows[0]["attorney_first_name"], "")

    def test_nobody_fits_pays_no_lookup_and_no_prompt(self):
        save_reading(self.pool, reading_entry())
        openrouter = self.client()

        output_rows, cost = self.process(engine=FakeEngine(predictions=[]), openrouter=openrouter)

        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertEqual(self.text_calls, [])
        self.assertAlmostEqual(cost, MATCH_COST)
        self.assertEqual(len(output_rows), 2)

    def test_lookup_off_pays_no_lookup(self):
        openrouter = self.client(default_extract=EXTRACT_WITHOUT_EMAIL)

        output_rows, _cost = self.process(openrouter=openrouter, lookup_enabled=False)

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertEqual(output_rows[0]["attorney_email"], "")

    def test_saved_answer_made_with_another_prompt_is_not_paid_again(self):
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry(PREDICTIONS))
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_A, "prompt_version": "an older prompt",
            "source": "native", "cost": 0.01, "email_lookup": True, "extract": EXTRACT_REPLY,
        })
        openrouter = self.client()

        output_rows, cost = self.process(
            engine=FakeEngine(predictions=[PREDICTIONS[0]]), openrouter=openrouter)

        self.assertEqual(cost, 0.0)
        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(output_rows[0]["expert"], EXPERT_A)

    def test_redo_changed_asks_the_expert_again(self):
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry(PREDICTIONS))
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_A, "prompt_version": "an older prompt",
            "source": "native", "cost": 0.01, "email_lookup": True, "extract": EXTRACT_REPLY,
        })
        openrouter = self.client()

        _output_rows, cost = self.process(
            engine=FakeEngine(predictions=[PREDICTIONS[0]]), openrouter=openrouter, redo_changed=True)

        self.assertAlmostEqual(cost, EXTRACT_COST)
        self.assertEqual(openrouter.completions.extract_calls, 1)

    def test_expert_without_prompts_gives_its_own_error_row(self):
        prompts = {EXPERT_B: PROMPTS_BY_EXPERT[EXPERT_B]}
        self.text_reply = {"text": "SCAN TEXT", "source": "ocr", "error": None, "cost": 0.0}

        output_rows, _cost = self.process(prompts=prompts)

        self.assertEqual([row["ocr_used"] for row in output_rows], ["TRUE", "TRUE"])

        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B])
        self.assertTrue(output_rows[0]["extract_error"].startswith("prompt:"))
        self.assertEqual(output_rows[0]["match_rank"], 1)
        self.assertEqual(output_rows[1]["extract_error"], "")

    def test_failed_text_is_one_failed_step_not_two(self):
        # The download or OCR step already says it failed. A second failed step would count one
        # failure twice on the screens.
        self.text_reply = {"text": "", "source": "", "error": "download: boom", "cost": 0.0}
        steps = RecordedSteps()

        self.process(steps=steps)

        self.assertEqual(steps.of("read"), [])

    def test_match_step_says_how_many_experts_were_not_answered(self):
        engine = FakeEngine()
        engine.unknown_list = [EXPERT_C, EXPERT_D]
        steps = RecordedSteps()

        self.process(engine=engine, steps=steps)

        self.assertEqual(steps.of("match")[0]["detail"],
                         f"2 experts: {EXPERT_A} 92, {EXPERT_B} 81; 2 not answered")

    def test_lookup_saved_by_another_expert_is_reused(self):
        saved = {
            "attorneys": [{
                "first_name": "Bo", "last_name": "Li", "email": "bo@ruizlaw.com",
                "phone": "", "address": "", "needs_email_search": True,
                "search_query": "asked of another expert", "email_source": "lookup",
                "email_check": "domain matches firm",
            }],
        }
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_C, "prompt_version": "pv1", "source": "native",
            "cost": 0.0, "email_lookup": True, "extract": saved,
        })
        openrouter = self.client(default_extract=EXTRACT_WITHOUT_EMAIL)

        output_rows, _cost = self.process(openrouter=openrouter)

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertEqual(output_rows[0]["attorney_email"], "bo@ruizlaw.com")
        self.assertEqual(output_rows[0]["search_query"], "asked of another expert")

    def test_added_columns_are_filled_and_come_last(self):
        output_rows, _cost = self.process()

        run_id, error = create_run(self.pool, "sheet-id", "input", None, "match", {})
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, [self.row()])
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        saved, error = finish_job(self.pool, job["id"], output_rows, 0.0, None)
        self.assertIsNone(error)
        self.assertTrue(saved)
        stored, error = run_output(self.pool, run_id)
        self.assertIsNone(error)

        header, table_rows = build_table(stored)
        first_extra = len(default_columns())
        for column in ("match_rank", "match_fit", "match_percent", "matched_experts",
                       "reader_summary"):
            self.assertGreaterEqual(header.index(column), first_extra)
        first = table_rows[0]
        self.assertEqual(first[header.index("match_rank")], 1)
        self.assertEqual(first[header.index("match_fit")], "strong_fit")
        self.assertEqual(first[header.index("match_percent")], 92)
        self.assertEqual(first[header.index("matched_experts")],
                         f"{EXPERT_A} 92; {EXPERT_B} 81")
        self.assertEqual(first[header.index("reader_summary")], SECRET_SUMMARY)

    def test_cost_is_the_sum_of_every_part(self):
        self.text_reply = {"text": "SCAN TEXT", "source": "ocr", "error": None, "cost": 0.02}
        openrouter = self.client(default_extract=EXTRACT_WITHOUT_EMAIL)

        _output_rows, cost = self.process(openrouter=openrouter, lookup_enabled=True)

        expected = 0.02 + READ_COST + MATCH_COST + 2 * EXTRACT_COST + LOOKUP_COST
        self.assertAlmostEqual(cost, expected)
        self.assertEqual(openrouter.completions.lookup_calls, 1)

    def test_steps_name_the_expert(self):
        steps = RecordedSteps()

        self.process(steps=steps)

        expert_steps = [step for step in steps.steps if step["step"] in ("cache", "extract")]
        self.assertEqual(len(expert_steps), 4)
        for step in expert_steps:
            self.assertTrue(step["detail"].startswith(f"{EXPERT_A}: ")
                            or step["detail"].startswith(f"{EXPERT_B}: "))
        for step in steps.of("extract"):
            self.assertIn("strong_fit, 1 attorneys", step["detail"])

    def test_details_hold_no_names_emails_or_summaries(self):
        steps = RecordedSteps()

        self.process(openrouter=self.client(default_extract=EXTRACT_WITHOUT_EMAIL), steps=steps)

        details = " ".join(steps.details())
        for secret in ("Ana", "Ruiz", "ana@", "Dee", "Okafor", "Bo", "Li", "bo@",
                       "SECRET", "example-firm"):
            self.assertNotIn(secret, details)

    def test_nothing_goes_to_tool_costs(self):
        self.process()

        self.assertEqual(self.rows_of("SELECT count(*) FROM tool_costs")[0][0], 0)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestWholeMatchRow(MatchRowTestCase):
    """The whole row with real store, reader and engine, and only the outside calls replaced."""

    HIGH_EXPERTS = (
        "al_vangura_motor_vehicle",
        "ariel_cohen_emergency_medicine",
        "crista_lopes_ai_software_ip",
        "medilex_medical",
    )

    def setUp(self):
        super().setUp()
        self.profiles, error = load_profiles(DEFAULT_PROFILES_PATH)
        self.assertIsNone(error)
        question, error = load_jev_question()
        self.assertIsNone(error)
        template, error = load_reader_prompt()
        self.assertIsNone(error)
        self.reader = {"template": template, "version": reader_version(template)}
        self.engine = JevEngine(
            None, "key", JEV_MODEL, question, self.profiles, 0.5, 0.5, MATCH_FULL_PROMPTS,
            summary_mode="reader", reader_version=self.reader["version"],
        )
        self.prompts = {
            expert: prompts_for(expert) for expert in self.HIGH_EXPERTS
        }

    def answers(self, high: bool) -> dict:
        answers = {}
        for expert in self.profiles:
            if high and expert in self.HIGH_EXPERTS:
                answers[expert] = {"type": "score", "probabilities": {"0": 0.1, "1": 0.2, "2": 0.7}}
            else:
                answers[expert] = {"type": "score", "probabilities": {"0": 0.7, "1": 0.2, "2": 0.1}}
        return answers

    def run_row(self, answers: dict, steps=None):
        self.match_states = []

        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            self.match_states.append(state)
            return answers, 0.0006, {"provider": "TypeSafe"}, None

        with patch("enrichment.jev_match.ask_decisions", fake_ask):
            return process_match_row(self.pool, None, self.client(), self.engine, self.reader,
                                     self.prompts, self.row(), True, False,
                                     steps=steps or NoSteps())

    def test_whole_row_with_matches_reads_matches_and_asks_the_best_experts(self):
        output_rows, cost = self.run_row(self.answers(high=True))

        self.assertEqual(self.match_states, [{"complaint_summary": SECRET_SUMMARY}])
        experts = [row["expert"] for row in output_rows]
        self.assertEqual(experts, [self.HIGH_EXPERTS[0], self.HIGH_EXPERTS[1],
                                   self.HIGH_EXPERTS[2], "medilex_medical"])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2, 3, "apart"])
        self.assertGreater(cost, 0.0)
        self.assertEqual(len(self.rows_of("SELECT url FROM readings")), 1)
        self.assertEqual(len(self.rows_of("SELECT url FROM matches")), 1)
        self.assertEqual(len(self.rows_of("SELECT url FROM extracts")), 4)

    def claimed_job(self) -> tuple[int, dict]:
        run_id, error = create_run(self.pool, "sheet-id", "input", None, "match", {})
        self.assertIsNone(error)
        _added, error = add_jobs(self.pool, run_id, [self.row()])
        self.assertIsNone(error)
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        return run_id, job

    def test_every_paid_step_lands_in_the_database_and_sums_to_the_cost(self):
        run_id, job = self.claimed_job()

        _output_rows, cost = self.run_row(self.answers(high=True),
                                          StepRecorder(self.pool, run_id, job["id"], 1))

        recorded = self.rows_of("SELECT step, cost FROM job_steps ORDER BY id")
        names = [row[0] for row in recorded]
        self.assertEqual(names[:2], ["read", "match"])
        self.assertEqual(names.count("extract"), 4)
        self.assertAlmostEqual(float(sum(row[1] for row in recorded)), cost)

    def test_saved_match_gives_the_same_rows_for_free(self):
        first_rows, first_cost = self.run_row(self.answers(high=True))
        second_rows, second_cost = self.run_row({})

        self.assertGreater(first_cost, 0.0)
        self.assertEqual(second_cost, 0.0)
        self.assertEqual(self.match_states, [])
        self.assertEqual(second_rows, first_rows)

    def test_saved_match_where_nobody_fits_keeps_the_best_percentage(self):
        first_rows, _cost = self.run_row(self.answers(high=False))
        second_rows, second_cost = self.run_row({})

        self.assertEqual(second_cost, 0.0)
        self.assertEqual(second_rows, first_rows)
        self.assertEqual(second_rows[0]["match_percent"], 30)

    def test_whole_row_without_matches_uses_the_readings_attorneys(self):
        output_rows, _cost = self.run_row(self.answers(high=False))

        self.assertEqual(self.match_states, [{"complaint_summary": SECRET_SUMMARY}])
        self.assertEqual(len(output_rows), 2)
        self.assertEqual({row["expert"] for row in output_rows}, {""})
        self.assertEqual({row["extract_error"] for row in output_rows}, {""})
        self.assertEqual({row["match_rank"] for row in output_rows}, {"none"})
        self.assertEqual(output_rows[0]["attorney_first_name"], "Ana")
        self.assertEqual(output_rows[0]["attorney_side"], "plaintiff")
        self.assertEqual(self.rows_of("SELECT url FROM extracts"), [])
        self.assertEqual(self.rows_of("SELECT url FROM readings"), [(URL,)])


class TestMatchColumns(unittest.TestCase):

    def test_add_match_columns_writes_only_known_match_columns(self):
        rows = [{"expert": "expert-a"}]

        add_match_columns(rows, 1, "strong_fit", 92, "expert-a 92", "a summary")

        self.assertEqual(set(rows[0]) - {"expert"},
                         set(MATCH_COLUMNS) - {"attorney_side"})

    def test_reading_rows_write_every_match_column(self):
        rows = reading_rows({"row_index": 2, LINK: URL}, READING, "native")

        self.assertTrue(rows)
        for column in MATCH_COLUMNS:
            self.assertIn(column, rows[0], column)
        self.assertEqual(rows[0]["attorney_side"], "plaintiff")


if __name__ == "__main__":
    unittest.main()
