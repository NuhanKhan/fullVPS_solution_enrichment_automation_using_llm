import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import (
    JEV_MODEL,
    MATCH_FROM_READING,
    MATCH_FULL_PROMPTS,
    READER_MAX_TOKENS,
)
from enrichment.db import apply_schema
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.export import build_table
from enrichment.format_output import MATCH_COLUMNS, default_columns
from enrichment.jev_match import JevEngine, load_jev_question, predictions_from_scores
from enrichment.job_queue import add_jobs, claim_job, create_run, finish_job, run_output
from enrichment.match_row import (
    TextOnce,
    add_match_columns,
    process_match_row,
    reading_rows,
)
from enrichment.pipeline import process_row, row_failed
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.steps import NoSteps, StepRecorder, now_utc
from enrichment.store import (
    save_extract,
    save_match,
    save_reading,
    save_reading_lookups,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 3

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, reading_lookups, readings, tool_costs, match_checks, matches, job_steps, jobs, runs, "
    "ocr_texts, extracts CASCADE"
)

LINK = "Complaint Link"
URL = "https://example.com/complaint.pdf"

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"
EXPERT_E = "expert-e"
EXPERT_F = "expert-f"
EXPERT_G = "expert-g"
APART_EXPERT = "expert-apart"
MEDILEX = "medilex_medical"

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
READING_WITH_CLAIMS = {**READING, "claims": ["medical malpractice", " wrongful death "]}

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
ALL_NAMED = {"all_named": True}

PREDICTIONS = [
    {"expert": EXPERT_A, "fit": "strong_fit", "confidence": 92, "reason": "", "apart": False},
    {"expert": EXPERT_B, "fit": "possible_fit", "confidence": 81, "reason": "", "apart": False},
]

MEDILEX_PREDICTION = {
    "expert": MEDILEX, "fit": "possible_fit", "confidence": 50, "reason": "", "apart": True,
}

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
        "lookup_rule": ALL_NAMED if expert == MEDILEX else LOOKUP_RULE,
        "fit_field": "expert_fit",
        "oneliner_rules": ONELINER_RULES,
    }


PROMPTS_BY_EXPERT = {
    expert: prompts_for(expert)
    for expert in (EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_F, EXPERT_G, APART_EXPERT, MEDILEX)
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

    def predictions(self, entry: dict, named: list[str] | tuple = ()) -> list[dict]:
        return list(self.predictions_list)


class RecordedSteps:
    """Stands in for StepRecorder, keeps every call in order."""

    last_failed = False

    def __init__(self):
        self.steps = []

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float, detail: str,
               meta: dict | None = None, reservation=None) -> None:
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

    def fake_text(self, pool, mistral, row_index, url, steps=None, month=None):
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
                redo_changed=False, reader=None, home_expert=None):
        if engine is None:
            engine = FakeEngine()
        if openrouter is None:
            openrouter = self.client()
        if steps is None:
            steps = NoSteps()
        return process_match_row(self.pool, self.mistral, openrouter, engine, reader or READER,
                                 PROMPTS_BY_EXPERT if prompts is None else prompts, self.row(),
                                 lookup_enabled, redo_changed, steps=steps, home_expert=home_expert)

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

    def test_sixth_ranked_expert_is_not_asked_but_is_named(self):
        # Best 5 since 2026-12-01 (MATCH_FULL_PROMPTS, was 3)
        predictions = [
            {"expert": expert, "fit": "possible_fit", "confidence": percent, "reason": "", "apart": False}
            for expert, percent in ((EXPERT_A, 92), (EXPERT_B, 81), (EXPERT_C, 75), (EXPERT_D, 66),
                                    (EXPERT_E, 61), (EXPERT_F, 48))
        ]
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions), openrouter=openrouter)

        self.assertEqual(openrouter.completions.extract_calls, 5)
        self.assertEqual([row["expert"] for row in output_rows],
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E])
        self.assertIn(f"{EXPERT_F} 48", output_rows[0]["matched_experts"])

    def test_a_sure_seventh_ranked_expert_is_asked_with_its_own_rank(self):
        # Since 2026-12-02 a ranked expert past the first five is asked at MATCH_SURE_CONFIDENCE or more
        predictions = [
            {"expert": expert, "fit": "possible_fit", "confidence": percent, "reason": "", "apart": False}
            for expert, percent in ((EXPERT_A, 99), (EXPERT_B, 98), (EXPERT_C, 97), (EXPERT_D, 96),
                                    (EXPERT_E, 96), (EXPERT_F, 94), (EXPERT_G, 95))
        ]
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions), openrouter=openrouter)

        self.assertEqual(openrouter.completions.extract_calls, 6)
        self.assertEqual([row["expert"] for row in output_rows],
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_G])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2, 3, 4, 5, 7])
        self.assertIn(f"{EXPERT_F} 94", output_rows[0]["matched_experts"])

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

    def test_only_an_apart_expert_below_its_cutoff_means_nobody_fits(self):
        scores = {APART_EXPERT: [0.5, 0.25, 0.25]}
        predictions = predictions_from_scores(scores, 0.3, 0.5, 8, {APART_EXPERT: 0.7})
        self.assertEqual(predictions, [])

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions, scores=scores))

        self.assertEqual([row["expert"] for row in output_rows], ["", ""])
        self.assertEqual({row["match_rank"] for row in output_rows}, {"none"})
        self.assertEqual({row["match_percent"] for row in output_rows}, {50})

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


class TestHomeExpert(MatchRowTestCase):
    """The expert whose file the complaint came from is always asked (user, 2026-12-13)."""

    def test_home_expert_nobody_predicted_is_asked_with_rank_home(self):
        openrouter = self.client()

        output_rows, _cost = self.process(openrouter=openrouter, home_expert=EXPERT_C)

        self.assertEqual(openrouter.completions.extract_calls, 3)
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B, EXPERT_C])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2, "home"])
        self.assertEqual(output_rows[2]["match_fit"], "")
        self.assertEqual(output_rows[2]["match_percent"], "")
        self.assertEqual(output_rows[2]["matched_experts"], output_rows[0]["matched_experts"])
        self.assertEqual(output_rows[2]["reader_summary"], SECRET_SUMMARY)

    def test_home_expert_ranked_sixth_keeps_its_rank_and_percent(self):
        predictions = [
            {"expert": expert, "fit": "possible_fit", "confidence": percent, "reason": "", "apart": False}
            for expert, percent in ((EXPERT_A, 92), (EXPERT_B, 81), (EXPERT_C, 75), (EXPERT_D, 66),
                                    (EXPERT_E, 61), (EXPERT_F, 48))
        ]
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(predictions=predictions), openrouter=openrouter,
                                          home_expert=EXPERT_F)

        self.assertEqual(openrouter.completions.extract_calls, 6)
        self.assertEqual(output_rows[-1]["expert"], EXPERT_F)
        self.assertEqual(output_rows[-1]["match_rank"], 6)
        self.assertEqual(output_rows[-1]["match_fit"], "possible_fit")
        self.assertEqual(output_rows[-1]["match_percent"], 48)

    def test_home_expert_among_the_chosen_is_asked_once(self):
        openrouter = self.client()

        output_rows, _cost = self.process(openrouter=openrouter, home_expert=EXPERT_B)

        self.assertEqual(openrouter.completions.extract_calls, 2)
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, EXPERT_B])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2])

    def test_nobody_fits_gives_the_home_experts_rows_instead_of_the_reading(self):
        scores = {EXPERT_A: [0.6, 0.1, 0.1]}
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(predictions=[], scores=scores),
                                          openrouter=openrouter, home_expert=EXPERT_D)

        self.assertEqual(openrouter.completions.extract_calls, 1)
        self.assertEqual({row["expert"] for row in output_rows}, {EXPERT_D})
        self.assertEqual({row["match_rank"] for row in output_rows}, {"home"})
        self.assertEqual({row["matched_experts"] for row in output_rows}, {f"{EXPERT_A} 20"})
        self.assertEqual({row["extract_error"] for row in output_rows}, {""})

    def test_failed_match_keeps_the_reading_and_asks_the_home_expert(self):
        openrouter = self.client()

        output_rows, _cost = self.process(engine=FakeEngine(error="jev: no usable expert"),
                                          openrouter=openrouter, home_expert=EXPERT_D)

        self.assertEqual(openrouter.completions.extract_calls, 1)
        reading_part = [row for row in output_rows if row["expert"] == ""]
        home_part = [row for row in output_rows if row["expert"] == EXPERT_D]
        self.assertEqual(len(reading_part), 2)
        self.assertEqual({row["extract_error"] for row in reading_part}, {"match: jev: no usable expert"})
        self.assertTrue(home_part)
        self.assertEqual({row["match_rank"] for row in home_part}, {"home"})
        self.assertEqual({row["extract_error"] for row in home_part}, {""})

    def test_failed_reading_with_readable_text_still_asks_the_home_expert(self):
        openrouter = self.client(reading_reply={"summary": "too short", "attorneys": []})
        engine = FakeEngine()

        output_rows, _cost = self.process(engine=engine, openrouter=openrouter, home_expert=EXPERT_D)

        self.assertEqual(engine.asked, [])
        self.assertEqual(openrouter.completions.extract_calls, 1)
        self.assertTrue(output_rows[0]["extract_error"].startswith("reader:"))
        home_part = [row for row in output_rows if row["expert"] == EXPERT_D]
        self.assertTrue(home_part)
        self.assertEqual({row["match_rank"] for row in home_part}, {"home"})
        self.assertEqual({row["reader_summary"] for row in home_part}, {""})

    def test_reading_expert_as_home_runs_its_own_prompt_when_the_reading_failed(self):
        openrouter = self.client(reading_reply={"summary": "too short", "attorneys": []})

        output_rows, _cost = self.process(openrouter=openrouter, home_expert=MEDILEX)

        self.assertEqual(openrouter.completions.extract_calls, 1)
        home_part = [row for row in output_rows if row["expert"] == MEDILEX]
        self.assertTrue(home_part)
        self.assertEqual({row["match_rank"] for row in home_part}, {"home"})

    def test_failed_text_asks_nobody(self):
        self.text_reply = {"text": "", "source": "", "error": "download: boom", "cost": 0.0}
        openrouter = self.client()

        output_rows, _cost = self.process(openrouter=openrouter, home_expert=EXPERT_D)

        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["download_error"], "download: boom")


class TestReadingExpertRows(MatchRowTestCase):
    """An expert in MATCH_FROM_READING is written from the neutral reading, not from its prompt."""

    def reading_predictions(self) -> list[dict]:
        return [dict(MEDILEX_PREDICTION)]

    def test_the_reading_is_the_only_expert_that_is_asked(self):
        self.assertIn(MEDILEX, MATCH_FROM_READING)

    def test_reading_rows_are_one_per_attorney_with_the_reading_fields(self):
        openrouter = self.client(reading_reply=READING_WITH_CLAIMS)

        output_rows, cost = self.process(
            engine=FakeEngine(predictions=self.reading_predictions()),
            openrouter=openrouter, lookup_enabled=False,
        )

        self.assertEqual(len(output_rows), 2)
        self.assertEqual([row["expert"] for row in output_rows], [MEDILEX, MEDILEX])
        self.assertEqual([row["match_rank"] for row in output_rows], ["apart", "apart"])
        self.assertEqual([row["match_percent"] for row in output_rows], [50, 50])
        self.assertEqual([row["match_fit"] for row in output_rows], ["possible_fit", "possible_fit"])
        self.assertEqual([row["attorney_side"] for row in output_rows], ["plaintiff", "defendant"])
        self.assertEqual([row["attorney_first_name"] for row in output_rows], ["Ana", "Dee"])
        self.assertEqual(output_rows[0]["plaintiff_firm"], "Ruiz LLP")
        self.assertEqual(output_rows[0]["case_name_short"], "A v B")
        self.assertEqual(output_rows[0]["claim_amount"], "500000")
        self.assertEqual(output_rows[0]["summary"], SECRET_SUMMARY)
        self.assertEqual(output_rows[0]["nature_of_suit"], "medical malpractice; wrongful death")
        self.assertEqual(output_rows[0]["outreach_one_liner"], "")
        self.assertEqual(output_rows[0]["extract_warning"], "")
        self.assertEqual(output_rows[0]["expert_fit"], "")
        self.assertEqual(output_rows[0]["confidence_score"], "")
        self.assertEqual(openrouter.completions.reader_calls, 1)
        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(self.text_calls, [URL])
        self.assertAlmostEqual(cost, READ_COST + MATCH_COST)
        self.assertFalse(row_failed(output_rows))

    def test_other_chosen_experts_still_run(self):
        predictions = [
            {"expert": EXPERT_A, "fit": "strong_fit", "confidence": 92, "reason": "", "apart": False},
            dict(MEDILEX_PREDICTION),
        ]
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=predictions), openrouter=openrouter, lookup_enabled=False,
        )

        self.assertEqual(openrouter.completions.extract_calls, 1)
        self.assertIn("EXPERT expert-a", openrouter.completions.extract_prompts[0])
        self.assertEqual([row["expert"] for row in output_rows], [EXPERT_A, MEDILEX, MEDILEX])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, "apart", "apart"])

    def test_missing_prompts_still_write_the_rows_without_a_lookup(self):
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.reading_predictions()), prompts={},
            openrouter=openrouter, lookup_enabled=True,
        )

        self.assertEqual(len(output_rows), 2)
        self.assertEqual(output_rows[0]["expert"], MEDILEX)
        self.assertEqual(output_rows[0]["attorney_email"], "ana@example-firm.test")
        self.assertEqual(output_rows[1]["attorney_email"], "")
        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertFalse(row_failed(output_rows))

    def test_one_extract_step_says_written_from_the_reading(self):
        steps = RecordedSteps()

        self.process(engine=FakeEngine(predictions=self.reading_predictions()),
                     lookup_enabled=False, steps=steps)

        extract_steps = steps.of("extract")
        self.assertEqual(len(extract_steps), 1)
        self.assertEqual((extract_steps[0]["status"], extract_steps[0]["cost"]), ("skipped", 0.0))
        self.assertEqual(extract_steps[0]["detail"], f"{MEDILEX}: written from the reading")
        self.assertEqual(steps.of("cache"), [])

    def test_a_saved_answer_of_the_expert_stays_the_same_and_is_not_used(self):
        saved_extract = {
            "attorneys": [{"first_name": "Saved", "last_name": "Person",
                           "email": "saved@example.test", "phone": "", "address": ""}],
            "case_name_short": "Saved v Saved",
            "plaintiff_firm": "Saved Firm",
            "expert_fit": "strong_fit",
        }
        save_extract(self.pool, {
            "url": URL, "expert": MEDILEX, "prompt_version": "pv1", "source": "native",
            "cost": 0.01, "email_lookup": True, "extract": saved_extract,
        })
        save_reading(self.pool, reading_entry())
        save_match(self.pool, match_entry([dict(MEDILEX_PREDICTION)]))
        openrouter = self.client()

        output_rows, cost = self.process(
            engine=FakeEngine(predictions=self.reading_predictions()), openrouter=openrouter,
            lookup_enabled=False, redo_changed=True,
        )

        stored = self.rows_of("SELECT extract FROM extracts")[0][0]
        self.assertEqual(stored, saved_extract)
        self.assertEqual(output_rows[0]["plaintiff_firm"], "Ruiz LLP")
        self.assertEqual(output_rows[0]["attorney_last_name"], "Ruiz")
        self.assertEqual(openrouter.completions.extract_calls, 0)
        self.assertAlmostEqual(cost, 0.0)

    def test_a_reading_without_attorneys_gives_one_row(self):
        openrouter = self.client(reading_reply=READING_WITHOUT_ATTORNEYS)

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.reading_predictions()), openrouter=openrouter,
            lookup_enabled=False,
        )

        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0]["expert"], MEDILEX)
        self.assertEqual(output_rows[0]["match_rank"], "apart")
        self.assertEqual(output_rows[0]["attorney_first_name"], "")

    def test_the_blank_one_liner_is_not_a_warning_and_other_experts_are_untouched(self):
        predictions = [
            {"expert": EXPERT_A, "fit": "strong_fit", "confidence": 92, "reason": "", "apart": False},
            dict(MEDILEX_PREDICTION),
        ]

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=predictions), lookup_enabled=False,
        )

        medilex_rows = [row for row in output_rows if row["expert"] == MEDILEX]
        expert_a_row = next(row for row in output_rows if row["expert"] == EXPERT_A)
        for row in medilex_rows:
            self.assertEqual(row["outreach_one_liner"], "")
            self.assertEqual(row["extract_warning"], "")
        self.assertEqual(expert_a_row["outreach_one_liner"], "An opening line.")
        self.assertEqual(expert_a_row["extract_warning"], "")

    def test_the_rows_of_a_scan_say_that_ocr_was_used(self):
        for source, expected in (("ocr", "TRUE"), ("native", "FALSE")):
            with self.subTest(source=source):
                save_reading(self.pool, {**reading_entry(), "source": source})

                output_rows, _cost = self.process(
                    engine=FakeEngine(predictions=self.reading_predictions()), lookup_enabled=False,
                )

                self.assertEqual([row["ocr_used"] for row in output_rows], [expected, expected])

    def test_an_expert_run_still_asks_the_reading_experts_prompt(self):
        openrouter = self.client()

        output_rows, cost = process_row(
            self.pool, self.mistral, openrouter, PROMPTS_BY_EXPERT[MEDILEX], MEDILEX, self.row(),
            False, False, text_source=lambda: {
                "text": "COMPLAINT TEXT", "source": "native", "error": None, "cost": 0.0,
            },
        )

        self.assertEqual(openrouter.completions.extract_calls, 1)
        self.assertIn(f"EXPERT {MEDILEX}", openrouter.completions.extract_prompts[0])
        self.assertEqual(output_rows[0]["expert"], MEDILEX)
        self.assertAlmostEqual(cost, EXTRACT_COST)


class TestReadingExpertLookups(MatchRowTestCase):
    """The lookups of the reading rows are remembered in reading_lookups, once per attorney and url."""

    def predictions(self) -> list[dict]:
        return [dict(MEDILEX_PREDICTION)]

    def reading_lookup_rows(self) -> list:
        return self.rows_of(
            "SELECT url, last_name, email, search_query FROM reading_lookups ORDER BY url, last_name"
        )

    def dee(self, name_last: str = "Okafor", email=None) -> dict:
        return {"first_name": "Dee", "last_name": name_last, "email": email,
                "phone": None, "address": None, "firm": "Okafor Law", "side": "defendant"}

    def test_first_run_looks_up_and_the_second_run_does_not(self):
        openrouter = self.client()

        first_rows, first_cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )
        calls_after_first = len(openrouter.completions.requests)
        second_rows, second_cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 1)
        self.assertEqual(len(self.reading_lookup_rows()), 1)
        self.assertEqual(second_rows, first_rows)
        self.assertAlmostEqual(first_cost, READ_COST + MATCH_COST + LOOKUP_COST)
        self.assertAlmostEqual(second_cost, 0.0)
        self.assertEqual(len(openrouter.completions.requests), calls_after_first)

    def test_a_last_name_with_a_suffix_is_paid_once(self):
        reading = {**READING, "attorneys": [self.dee(name_last="Okafor Jr.")]}
        save_reading(self.pool, reading_entry(reading=reading))
        openrouter = self.client()

        first_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )
        second_rows, second_cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 1)
        self.assertEqual(second_rows, first_rows)
        self.assertAlmostEqual(second_cost, 0.0)

    def test_reading_again_with_another_version_pays_no_lookup_again(self):
        openrouter = self.client()

        self.process(engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter)
        lookups_after_first = openrouter.completions.lookup_calls
        other_reader = {**READER, "version": "another-reader-version"}

        _rows, cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
            reader=other_reader,
        )

        self.assertEqual(openrouter.completions.lookup_calls, lookups_after_first)
        self.assertEqual(openrouter.completions.reader_calls, 2)
        self.assertAlmostEqual(cost, READ_COST)

    def test_a_lookup_saved_for_another_expert_is_used_here(self):
        saved = {
            "attorneys": [{
                **self.dee(), "needs_email_search": True, "search_query": "asked of another expert",
                "email_source": "lookup", "email_check": "domain matches firm",
            }],
        }
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_C, "prompt_version": "pv1", "source": "native",
            "cost": 0.0, "email_lookup": True, "extract": saved,
        })
        save_reading(self.pool, reading_entry())
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        dee = next(row for row in output_rows if row["attorney_last_name"] == "Okafor")
        self.assertEqual(dee["attorney_email"], saved["attorneys"][0].get("email") or "")

    def test_the_lookup_saved_here_is_used_by_another_expert_in_the_next_run(self):
        self.process(engine=FakeEngine(predictions=self.predictions()), openrouter=self.client())
        with self.pool.connection() as conn:
            conn.execute("TRUNCATE matches")
        openrouter = self.client(default_extract={
            **EXTRACT_REPLY,
            "attorneys": [{"first_name": "Dee", "last_name": "Okafor", "email": None,
                           "phone": "", "address": ""}],
        })

        output_rows, cost = self.process(
            engine=FakeEngine(predictions=[PREDICTIONS[0]]), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertEqual(output_rows[0]["expert"], EXPERT_A)
        self.assertEqual(output_rows[0]["attorney_email"], "bo@ruizlaw.com")
        self.assertAlmostEqual(cost, MATCH_COST + EXTRACT_COST)

    def test_found_beats_not_found_from_the_reading_table(self):
        save_reading_lookups(self.pool, URL, [{
            **self.dee(), "search_query": "asked here", "email_source": "", "email_check": "",
        }])
        saved = {
            "attorneys": [{
                **self.dee(email="dee@ruizlaw.com"), "needs_email_search": True,
                "search_query": "asked of another expert", "email_source": "lookup",
                "email_check": "domain matches firm",
            }],
        }
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_C, "prompt_version": "pv1", "source": "native",
            "cost": 0.0, "email_lookup": True, "extract": saved,
        })
        save_reading(self.pool, reading_entry())
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        dee = next(row for row in output_rows if row["attorney_last_name"] == "Okafor")
        self.assertEqual(dee["attorney_email"], "dee@ruizlaw.com")

    def test_found_beats_not_found_in_the_extracts(self):
        save_reading_lookups(self.pool, URL, [{
            **self.dee(email="dee@ruizlaw.com"), "search_query": "asked here",
            "email_source": "lookup", "email_check": "domain matches firm",
        }])
        saved = {
            "attorneys": [{
                **self.dee(), "needs_email_search": True, "search_query": "asked of another expert",
                "email_source": "", "email_check": "",
            }],
        }
        save_extract(self.pool, {
            "url": URL, "expert": EXPERT_C, "prompt_version": "pv1", "source": "native",
            "cost": 0.0, "email_lookup": True, "extract": saved,
        })
        save_reading(self.pool, reading_entry())
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        dee = next(row for row in output_rows if row["attorney_last_name"] == "Okafor")
        self.assertEqual(dee["attorney_email"], "dee@ruizlaw.com")

    def test_the_lookup_step_names_the_expert_and_no_person(self):
        steps = RecordedSteps()

        self.process(engine=FakeEngine(predictions=self.predictions()), steps=steps)

        lookups = steps.of("email_lookup")
        self.assertEqual(len(lookups), 1)
        self.assertAlmostEqual(lookups[0]["cost"], LOOKUP_COST)
        self.assertTrue(lookups[0]["detail"].startswith(f"{MEDILEX}: found"), lookups[0]["detail"])
        for text in ("dee", "okafor", "bo@"):
            self.assertNotIn(text, lookups[0]["detail"].lower())

    def test_one_table_that_cannot_be_read_does_not_hide_the_other(self):
        person = {
            **self.dee(email="dee@ruizlaw.com"), "needs_email_search": True,
            "search_query": "asked before", "email_source": "lookup",
            "email_check": "domain matches firm",
        }
        save_reading(self.pool, reading_entry())
        for broken in ("load_extracts_of_url", "load_reading_lookups"):
            with self.subTest(broken=broken):
                if broken == "load_extracts_of_url":
                    save_reading_lookups(self.pool, URL, [person])
                else:
                    save_extract(self.pool, {
                        "url": URL, "expert": EXPERT_C, "prompt_version": "pv1", "source": "native",
                        "cost": 0.0, "email_lookup": True, "extract": {"attorneys": [person]},
                    })
                openrouter = self.client()

                with patch(f"enrichment.match_row.{broken}", return_value=(None, "db: boom")):
                    output_rows, _cost = self.process(
                        engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
                    )

                self.assertEqual(openrouter.completions.lookup_calls, 0)
                dee = next(row for row in output_rows if row["attorney_last_name"] == "Okafor")
                self.assertEqual(dee["attorney_email"], "dee@ruizlaw.com")

    def test_not_found_is_remembered(self):
        openrouter = self.client(lookup_reply={"emails": []})

        self.process(engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter)
        self.process(engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter)

        self.assertEqual(openrouter.completions.lookup_calls, 1)
        stored = self.reading_lookup_rows()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0][2], "")

    def test_a_failed_lookup_is_not_remembered_and_leaves_the_row_done(self):
        openrouter = self.client(lookup_content="I could not find it.")

        output_rows, cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )
        self.process(engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter)

        self.assertEqual(openrouter.completions.lookup_calls, 2)
        self.assertEqual(self.reading_lookup_rows(), [])
        self.assertFalse(row_failed(output_rows))
        self.assertAlmostEqual(cost, READ_COST + MATCH_COST + LOOKUP_COST)

    def test_a_last_name_that_is_an_initial_is_not_looked_up(self):
        reading = {**READING, "attorneys": [self.dee(name_last="O")]}
        save_reading(self.pool, reading_entry(reading=reading))
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        self.assertEqual(self.reading_lookup_rows(), [])
        self.assertEqual(output_rows[0]["needs_email_search"], "TRUE")
        self.assertEqual(output_rows[0]["search_query"], "")

    def test_lookup_off_fills_the_columns_without_a_call(self):
        openrouter = self.client()

        output_rows, _cost = self.process(
            engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
            lookup_enabled=False,
        )

        self.assertEqual(openrouter.completions.lookup_calls, 0)
        dee = next(row for row in output_rows if row["attorney_last_name"] == "Okafor")
        self.assertEqual(dee["needs_email_search"], "TRUE")
        self.assertEqual(dee["search_query"], "")
        self.assertEqual(dee["email_source"], "")
        self.assertEqual(dee["email_check"], "")

    def test_a_database_error_while_saving_is_not_a_failed_row(self):
        openrouter = self.client()

        with patch("enrichment.match_row.save_reading_lookups", return_value=(None, "db: boom")):
            output_rows, _cost = self.process(
                engine=FakeEngine(predictions=self.predictions()), openrouter=openrouter,
            )

        self.assertFalse(row_failed(output_rows))

    def test_a_database_error_while_loading_is_not_a_failed_row(self):
        with patch("enrichment.match_row.load_reading_lookups", return_value=(None, "db: boom")):
            output_rows, _cost = self.process(engine=FakeEngine(predictions=self.predictions()))

        self.assertFalse(row_failed(output_rows))


class TestWholeReadingRows(MatchRowTestCase):
    """Two complaints, one run and one rerun, with only the HTTP calls replaced."""

    RANKED = "ariel_cohen_emergency_medicine"

    def setUp(self):
        super().setUp()
        self.profiles, error = load_profiles(DEFAULT_PROFILES_PATH)
        self.assertIsNone(error)
        question, error = load_jev_question()
        self.assertIsNone(error)
        self.engine = JevEngine(
            None, "key", JEV_MODEL, question, self.profiles, 0.3, 0.5, 8,
            summary_mode="reader", reader_version=READER["version"],
        )
        self.prompts = {expert: prompts_for(expert) for expert in (self.RANKED, MEDILEX)}

    def answers(self) -> dict:
        answers = {}
        for expert in self.profiles:
            if expert == MEDILEX:
                probabilities = {"0": 0.3, "1": 0.2, "2": 0.5}
            elif expert == self.RANKED:
                probabilities = {"0": 0.1, "1": 0.2, "2": 0.7}
            else:
                probabilities = {"0": 0.8, "1": 0.15, "2": 0.05}
            answers[expert] = {"type": "score", "probabilities": probabilities}
        return answers

    def run_one(self, openrouter, url: str, row_index: int):
        def fake_ask(*args, **kwargs):
            return self.answers(), MATCH_COST, {"provider": "TypeSafe"}, None

        with patch("enrichment.jev_match.ask_decisions", side_effect=fake_ask):
            return process_match_row(
                self.pool, self.mistral, openrouter, self.engine, READER, self.prompts,
                {"row_index": row_index, LINK: url}, True, False, steps=NoSteps(),
            )

    def test_two_complaints_a_run_and_a_rerun_count_every_call_and_dollar(self):
        openrouter = self.client()
        urls = (URL, "https://example.com/second.pdf")
        first_cost = 0.0
        for index, url in enumerate(urls):
            _rows, cost = self.run_one(openrouter, url, index + 1)
            first_cost += cost

        calls_after_first = len(openrouter.completions.requests)
        reader_calls = openrouter.completions.reader_calls
        extract_calls = openrouter.completions.extract_calls
        lookup_calls = openrouter.completions.lookup_calls
        second_cost = 0.0
        for index, url in enumerate(urls):
            _rows, cost = self.run_one(openrouter, url, index + 1)
            second_cost += cost

        per_complaint = READ_COST + MATCH_COST + EXTRACT_COST + LOOKUP_COST
        self.assertEqual((reader_calls, extract_calls, lookup_calls), (2, 2, 2))
        self.assertAlmostEqual(first_cost, 2 * per_complaint)
        self.assertAlmostEqual(second_cost, 0.0)
        self.assertEqual(len(openrouter.completions.requests), calls_after_first)
        self.assertEqual(len(self.rows_of("SELECT url FROM readings")), 2)
        self.assertEqual(len(self.rows_of("SELECT url FROM matches")), 2)
        self.assertEqual(len(self.rows_of("SELECT url FROM extracts")), 2)
        self.assertEqual(len(self.rows_of("SELECT url FROM reading_lookups")), 2)


SPEC = {"case_name_spec": "A v. B", "expert_specialty_spec": "an air quality engineer",
        "expert_specialty_spec_no_article": "air quality engineer"}


class TestSpecCase(MatchRowTestCase):
    """A screened case none of our experts suits gets the three columns, and contacts of its own."""

    NAMED = "Tox One"
    def setUp(self):
        super().setUp()
        from_reading = {**prompts_for(MEDILEX), "from_reading": True}
        self.prompts = {**PROMPTS_BY_EXPERT, self.NAMED: from_reading, "": from_reading}
        self.specialty = "air quality engineer"
        self.experts = None

    def row(self) -> dict:
        row = {**super().row(), "screened_specialty": self.specialty, "Case Name": "Sheet Name v. B"}
        if self.experts is not None:
            row["screened_experts"] = self.experts
        return row

    def prediction(self, expert: str, fit: str = "possible_fit") -> dict:
        return {"expert": expert, "fit": fit, "confidence": 80, "reason": "", "apart": False}

    def run_case(self, *predictions: dict, **kwargs) -> tuple[list[dict], float]:
        return self.process(engine=FakeEngine(predictions=list(predictions)), prompts=self.prompts, **kwargs)

    def spec_of(self, output_row: dict) -> dict:
        return {column: output_row.get(column) for column in SPEC}

    def check_spec(self, rows: list[dict], wanted: dict | None) -> None:
        for output_row in rows:
            found = self.spec_of(output_row)
            if wanted is None:
                self.assertEqual(set(found.values()) - {None, ""}, set())
            else:
                self.assertEqual(found, wanted)

    def test_a_case_nobody_fits_has_the_columns_and_its_missing_emails_are_looked_up(self):
        openrouter = self.client()

        rows, cost = self.run_case(openrouter=openrouter)

        self.check_spec(rows, SPEC)
        self.assertEqual([(row["expert"], row["match_rank"]) for row in rows], [("", "none"), ("", "none")])
        self.assertEqual([row["attorney_email"] for row in rows], ["ana@example-firm.test", "bo@ruizlaw.com"])
        self.assertEqual([row["attorney_side"] for row in rows], ["plaintiff", "defendant"])
        self.assertEqual(rows[0]["reader_summary"], SECRET_SUMMARY)
        self.assertEqual(openrouter.completions.lookup_calls, 1)
        self.assertAlmostEqual(cost, READ_COST + MATCH_COST + LOOKUP_COST)

    def test_the_lookup_switch_and_saved_lookups_count_here_too(self):
        off = self.client()
        self.run_case(openrouter=off, lookup_enabled=False)
        self.assertEqual(off.completions.lookup_calls, 0)
        self.run_case(openrouter=self.client())
        again = self.client()
        rows, _cost = self.run_case(openrouter=again)
        self.assertEqual(again.completions.lookup_calls, 0)
        self.assertEqual(rows[1]["attorney_email"], "bo@ruizlaw.com")

    def test_a_case_without_a_specialty_stays_as_it_was(self):
        self.specialty = ""
        openrouter = self.client()

        rows, _cost = self.run_case(openrouter=openrouter)

        self.check_spec(rows, None)
        self.assertEqual(openrouter.completions.lookup_calls, 0)

    def test_a_possible_match_without_a_specialty_stays_as_it_was(self):
        self.specialty = ""
        rows, _cost = self.run_case(self.prediction(self.NAMED))
        self.check_spec(rows, None)

    def test_a_possible_match_by_title_is_no_suitable_expert(self):
        rows, _cost = self.run_case(self.prediction(self.NAMED))

        self.assertEqual({row["expert"] for row in rows}, {self.NAMED})
        self.check_spec(rows, SPEC)

    def test_a_strong_match_or_a_fit_by_a_prompt_leaves_them_blank(self):
        for prediction in (self.prediction(self.NAMED, "strong_fit"), self.prediction(EXPERT_A)):
            with self.subTest(expert=prediction["expert"]):
                rows, _cost = self.run_case(prediction, self.prediction(MEDILEX))
                self.check_spec(rows, None)

    def test_when_every_prompt_says_no_the_contacts_come_from_the_reading(self):
        openrouter = self.client(default_extract={**EXTRACT_REPLY, "expert_fit": "not_fit"})

        rows, cost = self.run_case(self.prediction(EXPERT_A, "strong_fit"), openrouter=openrouter)

        self.assertAlmostEqual(cost, READ_COST + MATCH_COST + EXTRACT_COST + LOOKUP_COST)
        self.assertEqual([(row["expert"], row["attorney_email"]) for row in rows],
                         [(EXPERT_A, "bo@example.com"), ("", "ana@example-firm.test"), ("", "bo@ruizlaw.com")])
        self.check_spec(rows, SPEC)
        self.assertEqual(rows[2]["match_rank"], "none")

    def test_a_no_beside_a_possible_match_by_title_adds_no_second_set_of_contacts(self):
        openrouter = self.client(default_extract={**EXTRACT_REPLY, "expert_fit": "not_fit"})

        rows, _cost = self.run_case(self.prediction(EXPERT_A), self.prediction(self.NAMED), openrouter=openrouter)

        self.assertEqual({row["expert"] for row in rows}, {EXPERT_A, self.NAMED})
        self.check_spec(rows, SPEC)

    def test_a_failed_expert_leaves_the_case_open(self):
        failing = self.client(default_extract={"attorneys": "nothing"})
        rows, _cost = self.run_case(self.prediction(EXPERT_A), self.prediction(self.NAMED), openrouter=failing)
        self.check_spec(rows, None)

    def test_a_case_no_title_covers_has_the_columns_beside_a_match(self):
        self.experts = []
        for prediction in (self.prediction(self.NAMED, "strong_fit"), self.prediction(EXPERT_A)):
            with self.subTest(expert=prediction["expert"]):
                rows, _cost = self.run_case(prediction)
                self.assertEqual({row["expert"] for row in rows}, {prediction["expert"]})
                self.check_spec(rows, SPEC)

    def test_a_case_a_title_covers_keeps_them_blank_beside_a_strong_match(self):
        self.experts = [self.NAMED]
        rows, _cost = self.run_case(self.prediction(self.NAMED, "strong_fit"))
        self.check_spec(rows, None)

    def test_a_failed_expert_leaves_a_case_no_title_covers_open(self):
        self.experts = []
        failing = self.client(default_extract={"attorneys": "nothing"})
        rows, _cost = self.run_case(self.prediction(EXPERT_A), self.prediction(self.NAMED, "strong_fit"),
                                    openrouter=failing)
        self.check_spec(rows, None)

    def test_a_failed_match_leaves_the_case_open(self):
        rows, _cost = self.process(engine=FakeEngine(error="decisions: HTTP 500"), prompts=self.prompts)
        self.assertEqual(rows[0]["extract_error"], "match: decisions: HTTP 500")
        self.check_spec(rows, None)

    def test_without_a_readers_case_name_the_sheets_name_is_used(self):
        openrouter = self.client(reading_reply={**READING, "case_name_short": None})

        rows, _cost = self.run_case(openrouter=openrouter)

        self.assertEqual(rows[0]["case_name_spec"], "Sheet Name v. B")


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
                answers[expert] = {"type": "score", "probabilities": {"0": 0.8, "1": 0.15, "2": 0.05}}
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
                                   self.HIGH_EXPERTS[2], "medilex_medical", "medilex_medical"])
        self.assertEqual([row["match_rank"] for row in output_rows], [1, 2, 3, "apart", "apart"])
        self.assertGreater(cost, 0.0)
        self.assertEqual(len(self.rows_of("SELECT url FROM readings")), 1)
        self.assertEqual(len(self.rows_of("SELECT url FROM matches")), 1)
        self.assertEqual(len(self.rows_of("SELECT url FROM extracts")), 3)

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

        recorded = self.rows_of("SELECT step, cost, detail FROM job_steps ORDER BY id")
        names = [row[0] for row in recorded]
        self.assertEqual(names[:2], ["read", "match"])
        self.assertEqual(names.count("extract"), 4)
        skipped = [row for row in recorded if row[0] == "extract" and float(row[1]) == 0.0]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0][2], "medilex_medical: written from the reading")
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
        self.assertEqual(second_rows[0]["match_percent"], 20)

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
