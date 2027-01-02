import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

import main
from enrichment import pipeline
from enrichment.config import (
    ESTIMATED_COST_PER_MATCH_ROW,
    ESTIMATED_COST_PER_READING,
    ESTIMATED_LLM_COST_PER_ROW,
    JEV_MODEL,
    MATCH_LEFT_OUT,
    MATCH_RUN_EXPERT,
    OPENROUTER_API_KEY,
    READER_MAX_TOKENS,
)
from enrichment.db import apply_schema
from enrichment.job_queue import (
    add_jobs,
    claim_job,
    create_run,
    finish_job,
    finish_run,
    get_run,
    run_jobs,
    start_retry,
)
from enrichment.match_pipeline import (
    load_hubspot_setup,
    load_match_setup,
    make_engine,
    match_estimate,
    match_plan,
    match_prompt_change_error,
    repeats_message,
    resume_match_run,
    run_match_pipeline,
    split_repeats,
)
from enrichment.pipeline import retry_plan
from enrichment.screening_run import load_screening_prompts
from enrichment.screening_store import save_screening
from enrichment.store import save_extract, save_match, save_reading
from match_tool import build_engine
from tests.test_board_runner import FakeService

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 6

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, reading_lookups, readings, tool_costs, match_checks, matches, job_steps, jobs, runs, "
    "ocr_texts, extracts CASCADE"
)

LINK = "Complaint Link"
SHEET_ID = "match-sheet"
SHEET_LINK = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
INPUT_TAB = "Input"

URL_A = "https://example.com/a.pdf"
URL_B = "https://example.com/b.pdf"
URL_C = "https://example.com/c.pdf"
FORMSITE_URL = "https://example.formsite.com/f/1"

EXPERT_A = "ariel_cohen_emergency_medicine"
EXPERT_B = "crista_lopes_ai_software_ip"
MEDILEX = "medilex_medical"
SOLOMON = "kenneth_solomon_slip_and_fall"

READ_COST = 0.01
EXTRACT_COST = 0.01
LOOKUP_COST = 0.01
MATCH_COST = 0.004

HIGH_SCORES = [0.05, 0.15, 0.8]
LOW_SCORES = [0.8, 0.15, 0.05]

SUMMARY = (
    "FORURL={url} the plaintiff sues a clinic over a missed diagnosis and a premature discharge. "
    "The complaint says the patient returned the next day in distress and that the staff did not "
    "act on the warning signs. It asks for damages for the injury and names the treating doctor "
    "and the clinic as defendants."
)

READING = {
    "case_name_short": "A v B",
    "plaintiff_firm": "Ruiz LLP",
    "claim_amount": "500000",
    "summary": SUMMARY.format(url=URL_A),
    "attorneys": [
        {"first_name": "Ana", "last_name": "Ruiz", "email": "ana@example-firm.test",
         "phone": None, "address": None, "firm": "Ruiz Law", "side": "plaintiff"},
    ],
}

EXTRACT_REPLY = {
    "attorneys": [
        {"first_name": "Bo", "last_name": "Li", "email": "bo@example.com", "phone": "", "address": ""},
    ],
    "case_name_short": "A v B",
    "summary": "Expert summary.",
    "expert_fit": "strong_fit",
    "outreach_one_liner": "An opening line.",
}

NO_FIT_REPLY = {**EXTRACT_REPLY, "expert_fit": None}


def scores_for(high: list[str], profiles) -> dict:
    scores = {}
    for expert in profiles:
        if expert in high:
            scores[expert] = list(HIGH_SCORES)
        else:
            scores[expert] = list(LOW_SCORES)
    return scores


def row(url: str, row_index: int = 2) -> dict:
    return {"row_index": row_index, LINK: url}


def fake_text_reply(url: str) -> dict:
    if "formsite" in url:
        return {"text": "", "source": "", "error": "strip: no %PDF marker found", "cost": 0.0}
    return {"text": f"PDFTEXTURL={url}", "source": "native", "error": None, "cost": 0.0}


class FakeCompletions:
    """The reader, the expert prompts and the lookup, keyed by the url in the fake text."""

    def __init__(self):
        self.reader_calls = 0
        self.extract_prompts = []
        self.lookup_calls = 0
        self.fail_experts = []
        self.extract_reply = EXTRACT_REPLY
        self.lock = threading.Lock()

    def create(self, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        if kwargs.get("max_tokens") == READER_MAX_TOKENS:
            with self.lock:
                self.reader_calls += 1
            url = prompt.split("PDFTEXTURL=", 1)[1].split()[0]
            reading = {**READING, "summary": SUMMARY.format(url=url)}
            return self.response(json.dumps(reading), READ_COST, "CoreWeave")

        if "response_format" in kwargs:
            with self.lock:
                self.extract_prompts.append(prompt)
            for expert_prompt in self.fail_experts:
                if expert_prompt in prompt:
                    return self.response(json.dumps({"no_attorneys": True}), EXTRACT_COST, "CoreWeave")
            return self.response(json.dumps(self.extract_reply), EXTRACT_COST, "CoreWeave")

        with self.lock:
            self.lookup_calls += 1
        return self.response(json.dumps({"emails": ["bo@ruizlaw.com"]}), LOOKUP_COST, "Perplexity")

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

    def __init__(self):
        self.chat = SimpleNamespace(completions=FakeCompletions())

    @property
    def completions(self) -> FakeCompletions:
        return self.chat.completions


class CountingPool:
    """The real pool, counting how often something asks it for a connection."""

    def __init__(self, pool):
        self.pool = pool
        self.connections = 0

    def connection(self):
        self.connections += 1
        return self.pool.connection()


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class MatchPipelineTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        setup, error = load_match_setup()
        self.assertIsNone(error)
        self.setup = setup
        self.profiles = setup["profiles"]
        self.high_for = {URL_A: [EXPERT_A]}
        patchers = [
            patch("enrichment.match_row.get_text",
                  side_effect=lambda pool, mistral, row_index, url, steps=None, month=None:
                  fake_text_reply(url)),
            patch("enrichment.jev_match.ask_decisions",
                  side_effect=lambda *args, **kwargs: self.fake_ask_factory(self.high_for)(*args, **kwargs)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def service(self, rows: list[list]) -> FakeService:
        return FakeService({SHEET_ID: {INPUT_TAB: rows}})

    def tab(self) -> list[list]:
        return [["Complaint Link", "Case"], [URL_A, "case a"]]

    def rows(self, sql: str, params: tuple = ()) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def save_reading(self, url: str, summary: str | None = None) -> None:
        reading = {**READING, "summary": summary or SUMMARY.format(url=url)}
        saved, error = save_reading(self.pool, {
            "url": url, "version": self.setup["reader"]["version"], "reading": reading,
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def save_match(self, url: str, high: list[str]) -> None:
        self.save_match_scores(url, scores_for(high, self.profiles))

    def save_match_scores(self, url: str, scores: dict) -> None:
        saved, error = save_match(self.pool, {
            "url": url,
            "version": self.setup["jev_version"],
            "matches": [],
            "dropped": {},
            "raw": {"scores": scores, "unknown": []},
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def save_answer(self, url: str, expert: str, extract: dict | None = None,
                    prompt_version: str | None = None) -> None:
        if prompt_version is None:
            prompt_version = self.setup["prompts_by_expert"][expert]["expert_version"]
        answer = extract if extract is not None else {
            "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": "bo@example.com",
                           "phone": "", "address": ""}],
            "expert_fit": "strong_fit",
        }
        saved, error = save_extract(self.pool, {
            "url": url, "expert": expert, "prompt_version": prompt_version,
            "source": "native", "cost": EXTRACT_COST, "email_lookup": True, "extract": answer,
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def fake_ask_factory(self, high_for: dict[str, list[str]]):
        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            summary = state["complaint_summary"]
            url = summary.split("FORURL=", 1)[1].split()[0]
            high = high_for.get(url, [])
            answers = {}
            for expert in questions:
                probabilities = HIGH_SCORES if expert in high else LOW_SCORES
                answers[expert] = {
                    "type": "score",
                    "probabilities": {
                        "0": probabilities[0], "1": probabilities[1], "2": probabilities[2],
                    },
                }
            return answers, MATCH_COST, {"provider": "TypeSafe", "tokens_in": 40, "tokens_out": 7}, None
        return fake_ask

    def run_pipeline(self, rows: list[list], openrouter: FakeOpenRouter | None = None,
                     high_for: dict | None = None, prompt_change: str = "stop",
                     lookup_enabled: bool = False, max_cost: float | None = None,
                     dry_run: bool = False, workers: int = 1,
                     make_session=None, home_expert: str | None = None) -> tuple[dict | None, str | None]:
        if openrouter is None:
            openrouter = FakeOpenRouter()
        if high_for is not None:
            self.high_for.clear()
            self.high_for.update(high_for)
        if make_session is None:
            make_session = lambda: None
        return run_match_pipeline(
            self.pool, self.service(rows), None, openrouter, SHEET_LINK, None, None, 2, None,
            lookup_enabled, prompt_change, dry_run, max_cost, workers,
            make_session=make_session, home_expert=home_expert,
        )

    def job_rows(self, run_id: int) -> list[dict]:
        jobs, error = run_jobs(self.pool, run_id)
        self.assertIsNone(error)
        rows = []
        for job in jobs:
            rows.extend(job["output_rows"] or [])
        return rows


class TestSplitRepeats(unittest.TestCase):

    def test_repeats_are_left_out_in_selection_order(self):
        selected = [row(URL_A, 2), row(URL_B, 3), row(URL_A, 4), row(URL_B, 5)]

        first, repeats = split_repeats(selected)

        self.assertEqual([entry["row_index"] for entry in first], [2, 3])
        self.assertEqual([entry["row_index"] for entry in repeats], [4, 5])

    def test_links_that_differ_only_in_spaces_are_repeats(self):
        selected = [row(URL_A, 2), row(f"  {URL_A} ", 3)]

        first, repeats = split_repeats(selected)

        self.assertEqual(len(first), 1)
        self.assertEqual([entry["row_index"] for entry in repeats], [3])

    def test_a_tab_without_repeats_is_unchanged(self):
        selected = [row(URL_A, 2), row(URL_B, 3)]

        first, repeats = split_repeats(selected)

        self.assertEqual(first, selected)
        self.assertEqual(repeats, [])

    def test_repeats_message_names_at_most_twenty_rows(self):
        repeats = [row(URL_A, index) for index in range(2, 30)]

        message = repeats_message(repeats)

        self.assertIn("28 repeats", message)
        self.assertNotIn("30", message)
        self.assertEqual(len(message.split(": ")[-1].split(", ")), 20)


class TestSetup(MatchPipelineTestCase):

    def test_a_missing_profiles_file_is_an_error_naming_the_path(self):
        path = "/does/not/exist/profiles.json"

        setup, error = load_match_setup(path)

        self.assertIsNone(setup)
        self.assertTrue(error.startswith("profiles:"), error)
        self.assertIn(path, error)

    def test_no_expert_file_is_called_match(self):
        experts_dir = os.path.join(os.path.dirname(__file__), "..", "prompts", "experts")

        self.assertFalse(os.path.exists(os.path.join(experts_dir, f"{MATCH_RUN_EXPERT}.txt")))

    def test_engine_version_equals_the_tools(self):
        args = SimpleNamespace(engine="jev", summary="reader", dry_run=True)
        tool, error = build_engine(args, self.setup["profiles"], self.setup["reader"]["version"])
        self.assertIsNone(error)

        self.assertEqual(make_engine(self.setup, None).version, tool.version)

    def test_every_profile_has_its_prompts(self):
        # Changed on purpose 2026-12-13: a left-out expert has prompts but no place in the ranking
        self.assertTrue(set(self.setup["profiles"]) <= set(self.setup["prompts_by_expert"]))
        for expert, prompts in self.setup["prompts_by_expert"].items():
            self.assertIn("expert", prompts, expert)
            self.assertIn("expert_version", prompts, expert)
            self.assertIn("fit_field", prompts, expert)

    def test_left_out_expert_has_prompts_but_is_not_ranked(self):
        # User, 2026-12-13: Solomon's prompt is Andre's word for word
        self.assertEqual(MATCH_LEFT_OUT, (SOLOMON,))
        self.assertIn(SOLOMON, self.setup["prompts_by_expert"])
        self.assertNotIn(SOLOMON, self.setup["profiles"])
        self.assertIn("anthony_andre_slip_and_fall", self.setup["profiles"])

    def test_the_match_version_follows_the_left_out_list(self):
        everyone, error = load_match_setup(left_out=())
        self.assertIsNone(error)

        self.assertIn(SOLOMON, everyone["profiles"])
        self.assertNotEqual(everyone["jev_version"], self.setup["jev_version"])
        self.assertEqual(set(everyone["prompts_by_expert"]), set(self.setup["prompts_by_expert"]))

    def test_profile_without_a_prompt_stops_before_a_run_is_created(self):
        original = pipeline.load_prompts

        def fake_load(expert):
            if expert == EXPERT_A:
                return None, f"prompt prompts/experts/{expert}.txt: no such file"
            return original(expert)

        with patch("enrichment.match_pipeline.load_prompts", side_effect=fake_load):
            setup, error = load_match_setup()
            summary, run_error = run_match_pipeline(
                self.pool, None, None, None, SHEET_LINK, None, None, 2, None, False, "stop",
                True, None, 1, make_session=lambda: None,
            )

        self.assertIsNone(setup)
        self.assertTrue(error.startswith("prompt:"), error)
        self.assertIn(EXPERT_A, error)
        self.assertEqual(error, run_error)
        self.assertIsNone(summary)
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 0)


class TestPlan(MatchPipelineTestCase):

    def test_plan_of_a_new_tab(self):
        selected = [row(URL_A), row(URL_B), row(URL_C)]

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["complaints"], 3)
        self.assertEqual(plan["no pdf"], 0)
        self.assertEqual(plan["repeats"], 0)
        self.assertEqual(plan["readings saved"], 0)
        self.assertEqual(plan["matches saved"], 0)
        self.assertEqual(plan["to read"], 3)
        self.assertEqual(plan["to match"], 3)
        self.assertEqual(plan["answers saved"], 0)
        self.assertEqual(plan["answers to buy"], 0)
        self.assertEqual(plan["lookups owed"], 0)
        self.assertEqual(plan["answers with an older prompt"], 0)
        self.assertAlmostEqual(match_estimate(plan), 3 * ESTIMATED_COST_PER_MATCH_ROW)

    def test_plan_counts_saved_readings_matches_and_answers(self):
        selected = [row(URL_A), row(URL_B), row(URL_C)]
        self.save_reading(URL_A)
        self.save_reading(URL_B)
        self.save_match(URL_A, [EXPERT_A, EXPERT_B])
        self.save_answer(URL_A, EXPERT_A)

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["complaints"], 3)
        self.assertEqual(plan["readings saved"], 2)
        self.assertEqual(plan["matches saved"], 1)
        self.assertEqual(plan["to read"], 1)
        self.assertEqual(plan["to match"], 2)
        self.assertEqual(plan["answers saved"], 1)
        self.assertEqual(plan["answers to buy"], 1)
        expected = (ESTIMATED_COST_PER_MATCH_ROW
                    + (ESTIMATED_COST_PER_MATCH_ROW - ESTIMATED_COST_PER_READING)
                    + ESTIMATED_LLM_COST_PER_ROW)
        self.assertAlmostEqual(match_estimate(plan), expected)

    def test_plan_counts_the_home_experts_answer_to_buy(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])

        without, error = match_plan(self.pool, selected, self.setup)
        self.assertIsNone(error)
        with_home, error = match_plan(self.pool, selected, self.setup, home_expert=EXPERT_B)
        self.assertIsNone(error)

        self.assertEqual(without["answers to buy"], 1)
        self.assertEqual(with_home["answers to buy"], 2)

    def test_plan_counts_a_kept_older_answer_as_saved(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])
        self.save_answer(URL_A, EXPERT_A, prompt_version="an older prompt")

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["answers saved"], 1)
        self.assertEqual(plan["answers to buy"], 0)
        self.assertEqual(plan["answers with an older prompt"], 1)

    def test_answer_without_fit_is_to_buy(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])
        self.save_answer(URL_A, EXPERT_A, extract={
            "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": "bo@example.com"}],
            "expert_fit": None,
        })

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["answers saved"], 0)
        self.assertEqual(plan["answers to buy"], 1)

    def test_plan_counts_lookups_owed(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])
        self.save_answer(URL_A, EXPERT_A, extract={
            "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None,
                           "phone": "", "address": ""}],
            "expert_fit": "strong_fit",
        })

        owed, error = match_plan(self.pool, selected, self.setup, lookup_enabled=True)
        off, error_off = match_plan(self.pool, selected, self.setup, lookup_enabled=False)

        self.assertIsNone(error)
        self.assertIsNone(error_off)
        self.assertEqual(owed["lookups owed"], 1)
        self.assertEqual(off["lookups owed"], 0)

    def test_reading_expert_rows_are_neither_saved_nor_to_buy(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        scores = {expert: list(LOW_SCORES) for expert in self.profiles}
        scores[MEDILEX] = [0.3, 0.2, 0.5]
        self.save_match_scores(URL_A, scores)

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual((plan["answers saved"], plan["answers to buy"]), (0, 0))
        self.assertAlmostEqual(match_estimate(plan), 0.0)

    def test_reading_expert_plus_one_to_buy_counts_only_the_other_expert(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        scores = {expert: list(LOW_SCORES) for expert in self.profiles}
        scores[MEDILEX] = [0.3, 0.2, 0.5]
        scores[EXPERT_A] = list(HIGH_SCORES)
        self.save_match_scores(URL_A, scores)

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual((plan["answers saved"], plan["answers to buy"]), (0, 1))
        self.assertAlmostEqual(match_estimate(plan), ESTIMATED_LLM_COST_PER_ROW)

    def test_a_saved_old_answer_of_the_reading_expert_is_not_counted(self):
        selected = [row(URL_A)]
        self.save_reading(URL_A)
        scores = {expert: list(LOW_SCORES) for expert in self.profiles}
        scores[MEDILEX] = [0.3, 0.2, 0.5]
        self.save_match_scores(URL_A, scores)
        self.save_answer(URL_A, MEDILEX, prompt_version="an older prompt")

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual((plan["answers saved"], plan["answers to buy"]), (0, 0))
        self.assertEqual(plan["answers with an older prompt"], 0)
        self.assertAlmostEqual(match_estimate(plan), 0.0)

    def test_plan_counts_a_formsite_link_as_no_pdf(self):
        selected = [row(FORMSITE_URL), row(URL_A)]

        plan, error = match_plan(self.pool, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["no pdf"], 1)
        self.assertEqual(plan["to read"], 1)
        self.assertEqual(plan["to match"], 1)
        self.assertAlmostEqual(match_estimate(plan), ESTIMATED_COST_PER_MATCH_ROW)

    def test_plan_of_2000_complaints_makes_a_few_queries(self):
        selected = [row(f"https://example.com/{index}.pdf", index + 2) for index in range(2000)]
        counting = CountingPool(self.pool)

        plan, error = match_plan(counting, selected, self.setup)

        self.assertIsNone(error)
        self.assertEqual(plan["complaints"], 2000)
        self.assertLessEqual(counting.connections, 4)

    def test_older_prompt_message_says_up_to_and_the_plan_count(self):
        plan = {"answers with an older prompt": 4}

        message = match_prompt_change_error(plan, "stop")

        self.assertTrue(message.startswith("prompt:"))
        self.assertIn("up to 4 saved answers", message)
        self.assertIsNone(match_prompt_change_error(plan, "keep"))
        self.assertIsNone(match_prompt_change_error(plan, "redo"))


class TestDryRun(MatchPipelineTestCase):

    def test_dry_run_creates_nothing_and_builds_no_client(self):
        rows = [["Complaint Link", "Case"], [URL_A, "case a"], [URL_B, "case b"]]
        service = self.service(rows)

        def no_session():
            raise AssertionError("a dry run must not build a session")

        summary, error = run_match_pipeline(
            self.pool, service, None, None, SHEET_LINK, None, None, 2, None, False, "stop",
            True, None, 1, make_session=no_session,
        )

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["complaints"], 2)
        self.assertEqual(summary["estimated_cost_usd"], 2 * ESTIMATED_COST_PER_MATCH_ROW)
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 0)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs")[0][0], 0)


class TestOlderPrompts(MatchPipelineTestCase):

    def older_tab(self) -> list[list]:
        return [["Complaint Link", "Case"], [URL_A, "case a"]]

    def stored_older_answer(self) -> None:
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])
        saved, error = save_extract(self.pool, {
            "url": URL_A, "expert": EXPERT_A, "prompt_version": "an older prompt",
            "source": "native", "cost": EXTRACT_COST, "email_lookup": True,
            "extract": {
                "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": "bo@example.com",
                               "phone": "", "address": ""}],
                "expert_fit": "strong_fit",
            },
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def test_older_prompt_stops_the_run(self):
        self.stored_older_answer()
        openrouter = FakeOpenRouter()

        summary, error = self.run_pipeline(self.older_tab(), openrouter=openrouter)

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("prompt:"), error)
        self.assertIn("up to 1 saved answers", error)
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 0)
        self.assertEqual(openrouter.completions.extract_prompts, [])

    def test_keep_old_uses_it(self):
        self.stored_older_answer()
        openrouter = FakeOpenRouter()

        summary, error = self.run_pipeline(self.older_tab(), openrouter=openrouter,
                                           prompt_change="keep")

        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 0)
        self.assertEqual(openrouter.completions.extract_prompts, [])
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 1)

    def test_redo_changed_pays_for_it(self):
        self.stored_older_answer()
        openrouter = FakeOpenRouter()

        summary, error = self.run_pipeline(self.older_tab(), openrouter=openrouter,
                                           prompt_change="redo")

        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 0)
        self.assertEqual(len(openrouter.completions.extract_prompts), 1)


class TestMatchRun(MatchPipelineTestCase):

    def tab(self) -> list[list]:
        return [["Complaint Link", "Case"], [URL_A, "case a"]]

    def test_settings_hold_the_versions(self):
        summary, error = self.run_pipeline(self.tab())

        self.assertIsNone(error)
        run, error = get_run(self.pool, summary["run_id"])
        self.assertIsNone(error)
        self.assertEqual(run["expert"], MATCH_RUN_EXPERT)
        self.assertEqual(run["settings"]["reader_version"], self.setup["reader"]["version"])
        self.assertEqual(run["settings"]["match_version"], self.setup["jev_version"])
        self.assertEqual(run["settings"]["repeats"], 0)
        self.assertEqual(run["settings"]["prompt_change"], "stop")
        self.assertIs(run["settings"]["lookup_enabled"], False)

    def test_repeats_are_left_out_and_counted(self):
        rows = [
            ["Complaint Link", "Case"],
            [URL_A, "case a"],
            [URL_A, "case a again"],
            [URL_B, "case b"],
        ]
        openrouter = FakeOpenRouter()

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_pipeline(rows, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(summary["repeats"], 1)
        run, error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["repeats"], 1)
        jobs, error = run_jobs(self.pool, run["id"])
        self.assertEqual([job["input_row"]["row_index"] for job in jobs], [2, 4])
        self.assertIn("1 repeats", "\n".join(captured.output))


class TestHomeExpertRun(MatchPipelineTestCase):
    """The expert whose file the complaint came from is always asked (user, 2026-12-13)."""

    def tab(self) -> list[list]:
        return [["Complaint Link", "Case"], [URL_A, "case a"]]

    def test_home_expert_is_stored_on_the_run_and_asked(self):
        summary, error = self.run_pipeline(self.tab(), home_expert=EXPERT_B)

        self.assertIsNone(error)
        run, error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["home_expert"], EXPERT_B)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual([row["expert"] for row in rows if row["match_rank"] == 1], [EXPERT_A])
        self.assertEqual({row["match_rank"] for row in rows if row["expert"] == EXPERT_B}, {"home"})

    def test_without_a_home_expert_the_setting_is_empty_and_nobody_else_is_asked(self):
        summary, error = self.run_pipeline(self.tab())

        self.assertIsNone(error)
        run, error = get_run(self.pool, summary["run_id"])
        self.assertIsNone(run["settings"]["home_expert"])
        self.assertNotIn(EXPERT_B, {row["expert"] for row in self.job_rows(summary["run_id"])})

    def test_unknown_home_expert_stops_before_a_run_is_created(self):
        summary, error = self.run_pipeline(self.tab(), home_expert="nobody_at_all")

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("match:"), error)
        self.assertIn("nobody_at_all", error)
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 0)

    def test_unknown_home_expert_stops_a_dry_run_too(self):
        summary, error = self.run_pipeline(self.tab(), home_expert="nobody_at_all", dry_run=True)

        self.assertIsNone(summary)
        self.assertIn("nobody_at_all", error)

    def test_dry_run_plan_counts_the_home_experts_answer(self):
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])

        without, error = self.run_pipeline(self.tab(), dry_run=True)
        self.assertIsNone(error)
        with_home, error = self.run_pipeline(self.tab(), dry_run=True, home_expert=EXPERT_B)
        self.assertIsNone(error)

        self.assertEqual(without["answers to buy"], 1)
        self.assertEqual(with_home["answers to buy"], 2)

    def test_resume_plans_with_the_home_expert_of_the_run(self):
        settings = {
            "lookup_enabled": False, "prompt_change": "stop", "workers": 1, "max_cost": None,
            "repeats": 0, "reader_version": self.setup["reader"]["version"],
            "match_version": self.setup["jev_version"], "home_expert": EXPERT_B,
        }
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [row(URL_A)])

        with patch("enrichment.match_pipeline.match_plan", wraps=match_plan) as plan, \
                patch("enrichment.match_pipeline.runner.run_workers", return_value=({"run_id": run_id}, None)):
            _summary, error = resume_match_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None,
                                               make_session=lambda: None)

        self.assertIsNone(error)
        self.assertEqual(plan.call_args.kwargs["home_expert"], EXPERT_B)

    def test_a_left_out_expert_can_be_the_home_expert(self):
        summary, error = self.run_pipeline(self.tab(), home_expert=SOLOMON)

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual({row["match_rank"] for row in rows if row["expert"] == SOLOMON}, {"home"})

    def test_resume_asks_the_home_expert_stored_on_the_run(self):
        settings = {
            "lookup_enabled": False, "prompt_change": "stop", "workers": 1, "max_cost": None,
            "repeats": 0, "reader_version": self.setup["reader"]["version"],
            "match_version": self.setup["jev_version"], "home_expert": EXPERT_B,
        }
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [row(URL_A)])

        _summary, error = resume_match_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None,
                                           make_session=lambda: None)

        self.assertIsNone(error)
        rows = self.job_rows(run_id)
        self.assertEqual({row["match_rank"] for row in rows if row["expert"] == EXPERT_B}, {"home"})

    def test_resume_of_a_run_with_an_unknown_home_expert_is_refused(self):
        settings = {
            "lookup_enabled": False, "prompt_change": "stop", "workers": 1, "max_cost": None,
            "repeats": 0, "reader_version": self.setup["reader"]["version"],
            "match_version": self.setup["jev_version"], "home_expert": "nobody_at_all",
        }
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [row(URL_A)])

        summary, error = resume_match_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None,
                                          make_session=lambda: None)

        self.assertIsNone(summary)
        self.assertIn("nobody_at_all", error)


class TestScreenedRun(MatchPipelineTestCase):
    """A screened sheet: only the cases one of our experts covers, matched with the HubSpot experts."""

    CATEGORY = "consumer_claims"

    def setUp(self):
        super().setUp()
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM expert_contacts")
            conn.execute("DELETE FROM hubspot_experts")
            conn.execute("DELETE FROM screenings")
            conn.execute("INSERT INTO hubspot_experts (contact_id, first_name, last_name, job_title, expert_bio, "
                         "referral_fee) VALUES (1, 'Tox', 'One', 'Toxicology', 'Studies poisons.', 1000), "
                         "(2, 'Ari', 'Doc', 'Emergency', NULL, 500)")
            conn.execute("INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, 2)", (EXPERT_A,))
        prompts, error = load_screening_prompts(self.CATEGORY)
        self.assertIsNone(error)
        self.save_screening("r1", "Medical toxicologist", prompts["version"])
        self.save_screening("r2", "Archaeologist", prompts["version"])
        self.save_screening("r3", "Medical toxicologist", "an older prompt")
        self.high_for = {URL_A: ["Tox One", EXPERT_A], URL_B: ["Tox One"], URL_C: ["Tox One"]}

    def save_screening(self, radar: str, specialty: str, version: str, decision: str = "PRIORITY") -> None:
        needed = {"specialty": specialty, "relevant_experience": "e", "question_to_evaluate": "q"}
        saved, error = save_screening(self.pool, {
            "category": self.CATEGORY, "radar_link": radar, "version": version, "status": "ok", "kind": None,
            "row": {"row_index": 2}, "result": {"decision": decision, "primary_expert": needed, "secondary_expert": None},
            "flags": [], "raw_reply": "{}", "error": None, "cost": 0.0, "provider": "", "tokens_in": 0,
            "tokens_out": 0, "tokens_reasoning": 0, "seconds": 0.0,
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def tab(self) -> list[list]:
        return [["Radar Link", "Complaint Link"], [" r1 ", URL_A], ["r2", URL_B], ["r3", URL_C], ["r4", URL_C]]

    def run_screened(self, **kwargs):
        return run_match_pipeline(
            self.pool, self.service(self.tab()), None, kwargs.pop("openrouter", None) or FakeOpenRouter(), SHEET_LINK,
            None, None, 2, kwargs.pop("limit", None), kwargs.pop("lookup_enabled", False), "stop",
            kwargs.pop("dry_run", False), None, 1, make_session=lambda: None, screened=kwargs.pop("screened", self.CATEGORY),
            **kwargs,
        )

    def test_only_covered_cases_run_and_both_kinds_of_expert_write_rows(self):
        openrouter = FakeOpenRouter()

        summary, error = self.run_screened(openrouter=openrouter)

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual({row["pdf_url"] for row in rows}, {URL_A})
        self.assertEqual({row["expert"] for row in rows}, {EXPERT_A, "Tox One"})
        self.assertEqual(len(openrouter.completions.extract_prompts), 1)
        by_title = next(row for row in rows if row["expert"] == "Tox One")
        self.assertEqual((by_title["attorney_last_name"], by_title["match_fit"]), ("Ruiz", "strong_fit"))
        run, _error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["screened"], self.CATEGORY)

    def test_the_review_cases_run_on_their_own_when_asked_for(self):
        prompts, _error = load_screening_prompts(self.CATEGORY)
        self.save_screening("r3", "Medical toxicologist", prompts["version"], "REVIEW")

        with self.assertLogs(level="INFO") as logs:
            summary, error = self.run_screened(screened_decision="REVIEW")

        self.assertIsNone(error)
        self.assertEqual({row["pdf_url"] for row in self.job_rows(summary["run_id"])}, {URL_C})
        run, _error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["screened_decision"], "REVIEW")
        self.assertTrue(any("1 of 4 rows are REVIEW and covered" in line for line in logs.output))

    def test_the_priority_cases_stay_the_default(self):
        prompts, _error = load_screening_prompts(self.CATEGORY)
        self.save_screening("r3", "Medical toxicologist", prompts["version"], "REVIEW")

        summary, error = self.run_screened()

        self.assertIsNone(error)
        self.assertEqual({row["pdf_url"] for row in self.job_rows(summary["run_id"])}, {URL_A})
        run, _error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["screened_decision"], "PRIORITY")

    def test_the_uncovered_cases_run_on_their_own_when_asked_for(self):
        with self.assertLogs(level="INFO") as logs:
            summary, error = self.run_screened(screened_cases="uncovered")

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual({row["pdf_url"] for row in rows}, {URL_B})
        run, _error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["screened_cases"], "uncovered")
        self.assertTrue(any("1 of 4 rows are PRIORITY and uncovered" in line for line in logs.output))

    def test_all_runs_both_kinds_and_covered_stays_the_default(self):
        both, error = self.run_screened(dry_run=True, screened_cases="all")
        self.assertIsNone(error)
        self.assertEqual(both["complaints"], 2)
        prompts, _error = load_screening_prompts(self.CATEGORY)
        self.save_screening("r3", "Archaeologist", prompts["version"], "REVIEW")
        for cases, complaints in (("all", 2), ("uncovered", 1)):
            other, error = self.run_screened(dry_run=True, screened_cases=cases)
            self.assertIsNone(error)
            self.assertEqual(other["complaints"], complaints)
        summary, error = self.run_screened()
        self.assertIsNone(error)
        run, _error = get_run(self.pool, summary["run_id"])
        self.assertEqual(run["settings"]["screened_cases"], "covered")

    def test_an_uncovered_case_nobody_fits_has_the_expert_it_needs_and_its_contacts(self):
        self.high_for[URL_B] = []
        openrouter = FakeOpenRouter()
        with patch.dict(READING["attorneys"][0], {"email": None}):
            summary, error = self.run_screened(openrouter=openrouter, lookup_enabled=True, screened_cases="uncovered")

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual([(row["expert"], row["attorney_email"]) for row in rows], [("", "bo@ruizlaw.com")])
        self.assertEqual((rows[0]["case_name_spec"], rows[0]["expert_specialty_spec"],
                          rows[0]["expert_specialty_spec_no_article"]), ("A v. B", "an archaeologist", "archaeologist"))

    def test_an_uncovered_case_has_the_columns_beside_its_strong_match(self):
        summary, error = self.run_screened(screened_cases="uncovered")

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual({(row["expert"], row["match_fit"]) for row in rows}, {("Tox One", "strong_fit")})
        self.assertNotIn("", {row["expert_specialty_spec"] for row in rows})
        self.assertNotIn("", {row["case_name_spec"] for row in rows})

    def test_no_uncovered_case_is_an_error_that_says_so(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM screenings WHERE radar_link = 'r2'")

        summary, error = self.run_screened(screened_cases="uncovered")

        self.assertIsNone(summary)
        self.assertIn("is uncovered by our experts", error)

    def test_no_review_case_is_an_error_that_names_the_decision(self):
        summary, error = self.run_screened(screened_decision="REVIEW")

        self.assertIsNone(summary)
        self.assertIn("no screened REVIEW case", error)

    def test_only_hubspot_experts_are_asked_about(self):
        asked = []

        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            asked.append(set(questions))
            return self.fake_ask_factory(self.high_for)(session, api_key, model, state, questions)

        with patch("enrichment.jev_match.ask_decisions", side_effect=fake_ask):
            _summary, error = self.run_screened()

        self.assertIsNone(error)
        self.assertEqual(asked, [{"Tox One", EXPERT_A}])

    def scores(self, probabilities: dict):
        """Answer the matchmaker's questions with these probabilities per expert."""

        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            answers = {}
            for key in questions:
                none, possible, strong = probabilities.get(key, [0.98, 0.01, 0.01])
                answers[key] = {"type": "score", "probabilities": {"0": none, "1": possible, "2": strong}}
            return answers, MATCH_COST, {"provider": "TypeSafe", "tokens_in": 40, "tokens_out": 7}, None

        return patch("enrichment.jev_match.ask_decisions", side_effect=fake_ask)

    def add_person(self, contact_id: int, first: str, last: str, title: str) -> None:
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO hubspot_experts (contact_id, first_name, last_name, job_title, referral_fee) "
                         "VALUES (%s, %s, %s, %s, 100)", (contact_id, first, last, title))

    def test_a_possible_match_counts_only_for_the_expert_the_screening_named(self):
        self.add_person(3, "Bo", "Ray", "Appraiser")
        possible = [0.1, 0.7, 0.2]

        with self.scores({"Tox One": possible, "Bo Ray": possible}):
            summary, error = self.run_screened()

        self.assertIsNone(error)
        rows = self.job_rows(summary["run_id"])
        self.assertEqual({(row["expert"], row["match_fit"]) for row in rows}, {("Tox One", "possible_fit")})
        self.assertNotIn("screened_experts", rows[0])
        self.assertEqual(self.rows("SELECT detail FROM job_steps WHERE step = 'match'"), [("1 experts: Tox One 90",)])

    def test_plan_counts_the_answer_of_a_named_expert_beyond_the_best_five(self):
        with self.pool.connection() as conn:
            conn.execute("UPDATE hubspot_experts SET job_title = 'Medical toxicology' WHERE contact_id = 2")
        for number in range(10, 16):
            self.add_person(number, "Pal", f"N{number}", "Appraiser")
        self.setup, error = load_hubspot_setup(self.pool)
        self.assertIsNone(error)
        self.profiles = self.setup["profiles"]
        self.save_reading(URL_A)
        scores = {key: [0.02, 0.08, 0.9] for key in self.profiles}
        scores[EXPERT_A] = [0.3, 0.6, 0.1]
        self.save_match_scores(URL_A, scores)

        plan, error = self.run_screened(dry_run=True)

        self.assertIsNone(error)
        self.assertEqual((plan["to match"], plan["answers to buy"]), (0, 1))

    def test_the_cut_off_for_hubspot_experts_is_higher(self):
        setup, error = load_hubspot_setup(self.pool)
        self.assertIsNone(error)
        engine = make_engine(setup, None)
        weekly = make_engine(self.setup, None)
        entry = {"raw": {"scores": {"Tox One": [0.6, 0.1, 0.3]}}}

        self.assertEqual(engine.predictions(entry), [])
        self.assertEqual(len(weekly.predictions(entry)), 1)
        self.assertGreater(engine.estimated_cost, weekly.estimated_cost)
        self.assertNotEqual(setup["jev_version"], self.setup["jev_version"])
        self.assertEqual(engine.version, setup["jev_version"])

    def test_missing_emails_of_a_title_expert_are_looked_up(self):
        openrouter = FakeOpenRouter()
        with patch.dict(READING["attorneys"][0], {"email": None}):
            summary, error = self.run_screened(openrouter=openrouter, lookup_enabled=True)

        self.assertIsNone(error)
        rows = [row for row in self.job_rows(summary["run_id"]) if row["expert"] == "Tox One"]
        self.assertEqual(rows[0]["attorney_email"], "bo@ruizlaw.com")

    def test_dry_run_plans_the_covered_cases_only(self):
        plan, error = self.run_screened(dry_run=True)

        self.assertIsNone(error)
        self.assertEqual((plan["complaints"], plan["to read"]), (1, 1))

    def test_the_limit_counts_covered_cases_not_rows_of_the_tab(self):
        prompts, _error = load_screening_prompts(self.CATEGORY)
        self.save_screening("r3", "Medical toxicologist", prompts["version"])

        two, error = self.run_screened(dry_run=True, limit=2)
        self.assertIsNone(error)
        one, error = self.run_screened(dry_run=True, limit=1)
        self.assertIsNone(error)

        self.assertEqual((two["complaints"], one["complaints"]), (2, 1))

    def test_the_setup_refuses_an_empty_hubspot_copy(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM hubspot_experts")

        setup, error = load_hubspot_setup(self.pool)

        self.assertIsNone(setup)
        self.assertIn("no experts in the HubSpot copy", error)

    def test_plan_of_a_saved_case_buys_only_the_answer_of_the_expert_with_a_prompt(self):
        self.setup, error = load_hubspot_setup(self.pool)
        self.assertIsNone(error)
        self.profiles = self.setup["profiles"]
        self.save_reading(URL_A)
        self.save_match(URL_A, ["Tox One", EXPERT_A])

        plan, error = self.run_screened(dry_run=True)

        self.assertIsNone(error)
        self.assertEqual((plan["to read"], plan["to match"], plan["answers to buy"]), (0, 0, 1))

    def test_resume_matches_with_the_hubspot_experts_again(self):
        settings = {"lookup_enabled": False, "prompt_change": "stop", "workers": 1, "screened": self.CATEGORY}
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, settings)
        self.assertIsNone(error)
        add_jobs(self.pool, run_id, [row(URL_A)])

        _summary, error = resume_match_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None,
                                           make_session=lambda: None)

        self.assertIsNone(error)
        self.assertEqual({row["expert"] for row in self.job_rows(run_id)}, {EXPERT_A, "Tox One"})

    def test_a_wrong_category_or_an_empty_hubspot_copy_stops_before_a_run(self):
        summary, error = self.run_screened(screened="nothing_like_this")
        self.assertIsNone(summary)
        self.assertIn("nothing_like_this", error)
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM hubspot_experts")
        summary, error = self.run_screened()
        self.assertIsNone(summary)
        self.assertIn("no experts in the HubSpot copy", error)
        self.assertEqual(self.rows("SELECT count(*) FROM runs"), [(0,)])

    def test_a_category_where_nobody_is_covered_stops(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM screenings WHERE radar_link = 'r1'")

        summary, error = self.run_screened()

        self.assertIsNone(summary)
        self.assertIn("no screened PRIORITY case", error)


class TestResume(MatchPipelineTestCase):

    def stopped_run(self, settings: dict | None = None) -> int:
        stored = {
            "lookup_enabled": False,
            "prompt_change": "redo",
            "workers": 1,
            "max_cost": None,
            "repeats": 0,
            "reader_version": self.setup["reader"]["version"],
            "match_version": self.setup["jev_version"],
        }
        if settings is not None:
            stored.update(settings)
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, stored)
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, [row(URL_A)])
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        return run_id

    def test_resume_takes_everything_from_the_run(self):
        run_id = self.stopped_run()

        with patch("enrichment.match_pipeline.runner.run_workers",
                   return_value=({"run_id": run_id}, None)) as workers:
            summary, error = resume_match_run(
                self.pool, None, None, run_id, None, 1, None, make_session=lambda: None,
            )

        self.assertIsNone(error)
        self.assertEqual(summary, {"run_id": run_id})
        self.assertIs(workers.call_args.args[7], False)
        self.assertIs(workers.call_args.args[8], True)
        self.assertEqual(workers.call_args.args[5], run_id)
        self.assertIsNotNone(workers.call_args.kwargs["make_row_worker"])

    def test_resume_warns_when_a_version_changed(self):
        run_id = self.stopped_run({"reader_version": "old-reader", "match_version": "old-match"})

        with patch("enrichment.match_pipeline.runner.run_workers",
                   return_value=({"run_id": run_id}, None)), \
                self.assertLogs(level="WARNING") as captured:
            _summary, error = resume_match_run(
                self.pool, None, None, run_id, None, 1, None, make_session=lambda: None,
            )

        self.assertIsNone(error)
        warnings = [line for line in captured.output if "WARNING" in line and "version" in line.lower()]
        self.assertEqual(len(warnings), 1)
        self.assertIn("read and matched again", warnings[0])

    def test_changed_reader_means_the_rest_is_read_again(self):
        # What the warning says: a reading of another version is never used.
        run_id = self.stopped_run({"reader_version": "old-reader"})
        save_reading(self.pool, {"url": URL_A, "version": "old-reader", "reading": READING})
        openrouter = FakeOpenRouter()

        _summary, error = resume_match_run(
            self.pool, None, openrouter, run_id, None, 1, None, make_session=lambda: None,
        )

        self.assertIsNone(error)
        self.assertEqual(openrouter.completions.reader_calls, 1)

    def test_resume_after_a_crash_pays_only_what_is_missing(self):
        rows = [
            ["Complaint Link", "Case"],
            [URL_A, "case a"],
            [URL_B, "case b"],
        ]
        openrouter = FakeOpenRouter()

        summary, error = self.run_pipeline(rows, openrouter=openrouter, high_for={URL_A: [EXPERT_A]},
                                           max_cost=READ_COST)

        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 1)
        self.assertEqual(openrouter.completions.reader_calls, 1)
        self.assertEqual(len(openrouter.completions.extract_prompts), 1)

        resumed, error = resume_match_run(
            self.pool, None, openrouter, summary["run_id"], None, 1, None,
            make_session=lambda: None,
        )

        self.assertIsNone(error)
        self.assertEqual(resumed["jobs_left"], 0)
        self.assertEqual(openrouter.completions.reader_calls, 2)
        self.assertEqual(len(openrouter.completions.extract_prompts), 1)

    def test_retry_pays_only_the_failed_expert(self):
        high_for = {URL_A: [EXPERT_A, EXPERT_B]}
        openrouter = FakeOpenRouter()
        failed_prompt = self.setup["prompts_by_expert"][EXPERT_B]["expert"].splitlines()[0]
        openrouter.completions.fail_experts = [failed_prompt]

        summary, error = self.run_pipeline(self.tab(), openrouter=openrouter, high_for=high_for)

        self.assertIsNone(error)
        self.assertEqual(len(openrouter.completions.extract_prompts), 2)
        plan, error = retry_plan(self.pool, summary["run_id"])
        self.assertIsNone(error)
        self.assertEqual(len(plan["jobs"]), 1)

        openrouter.completions.fail_experts = []
        queued, error = start_retry(self.pool, summary["run_id"], [plan["jobs"][0]["id"]])
        self.assertIsNone(error)
        self.assertEqual(queued, 1)

        resumed, error = resume_match_run(
            self.pool, None, openrouter, summary["run_id"], None, 1, None,
            make_session=lambda: None,
        )

        self.assertIsNone(error)
        self.assertEqual(resumed["jobs_left"], 0)
        self.assertEqual(len(openrouter.completions.extract_prompts), 3)

    def test_retry_leaves_formsite_links(self):
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, {})
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, [row(FORMSITE_URL)])
        self.assertIsNone(error)
        self.assertEqual(added, 1)
        job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)
        output_rows = [{
            "row_index": job["row_index"], "expert": "", "download_error": "strip: no %PDF",
            "extract_error": "", "extract_warning": "",
        }]
        finished, error = finish_job(self.pool, job["id"], output_rows, 0.0, "strip: no %PDF")
        self.assertIsNone(error)
        self.assertTrue(finished)
        finish_run(self.pool, run_id, "finished")

        plan, error = retry_plan(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(plan["jobs"], [])
        self.assertEqual(plan["left_out"], 0)


class TestEveryValueArrives(MatchPipelineTestCase):
    """Each value the command was given reaches the call that uses it, in a run and in a resume."""

    def setUp(self):
        super().setUp()
        self.text_clients = []
        self.asked = []

        def fake_text(pool, mistral, row_index, url, steps=None, month=None):
            self.text_clients.append(mistral)
            return fake_text_reply(url)

        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            self.asked.append((session, api_key, model))
            return self.fake_ask_factory(self.high_for)(session, api_key, model, state, questions)

        for target, effect in (("enrichment.match_row.get_text", fake_text),
                               ("enrichment.jev_match.ask_decisions", fake_ask)):
            patcher = patch(target, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def no_email_client(self) -> FakeOpenRouter:
        openrouter = FakeOpenRouter()
        openrouter.completions.extract_reply = {
            **EXTRACT_REPLY,
            "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None, "phone": "", "address": ""}],
        }
        return openrouter

    def queued_run(self, **settings) -> int:
        stored = {"lookup_enabled": False, "prompt_change": "keep",
                  "reader_version": self.setup["reader"]["version"],
                  "match_version": self.setup["jev_version"], **settings}
        run_id, error = create_run(self.pool, SHEET_ID, INPUT_TAB, None, MATCH_RUN_EXPERT, stored)
        self.assertIsNone(error)
        _added, error = add_jobs(self.pool, run_id, [row(URL_A, 2), row(URL_B, 3)])
        self.assertIsNone(error)
        return run_id

    def resume(self, run_id: int, openrouter: FakeOpenRouter, **values) -> tuple[dict | None, str | None]:
        return resume_match_run(self.pool, values.get("mistral"), openrouter, run_id, values.get("expert"),
                                1, values.get("max_cost"),
                                make_session=values.get("make_session", lambda: None))

    def test_setup_and_engine_have_one_version(self):
        self.assertEqual(self.setup["jev_version"], make_engine(self.setup, None).version)

    def test_run_passes_the_clients_the_key_and_a_session_of_its_own_thread(self):
        mistral = object()
        session = object()

        _summary, error = run_match_pipeline(
            self.pool, self.service(self.tab()), mistral, FakeOpenRouter(), SHEET_LINK, None, None, 2, None,
            False, "stop", False, None, 1, make_session=lambda: session,
        )

        self.assertIsNone(error)
        self.assertEqual(self.text_clients, [mistral])
        self.assertEqual(self.asked, [(session, OPENROUTER_API_KEY, JEV_MODEL)])

    def test_resume_passes_the_clients_and_the_session(self):
        mistral = object()
        session = object()

        _summary, error = self.resume(self.queued_run(), FakeOpenRouter(), mistral=mistral,
                                      make_session=lambda: session)

        self.assertIsNone(error)
        self.assertEqual(self.text_clients, [mistral, mistral])
        self.assertEqual([entry[0] for entry in self.asked], [session, session])

    def test_lookup_switch_of_a_run(self):
        for enabled, lookups in ((False, 0), (True, 1)):
            with self.subTest(enabled=enabled):
                with self.pool.connection() as conn:
                    conn.execute("TRUNCATE extracts")
                openrouter = self.no_email_client()
                _summary, error = self.run_pipeline(self.tab(), openrouter=openrouter, lookup_enabled=enabled)
                self.assertIsNone(error)
                self.assertEqual(openrouter.completions.lookup_calls, lookups)

    def test_lookup_switch_of_a_resumed_run(self):
        for enabled, lookups in ((False, 0), (True, 1)):
            with self.subTest(enabled=enabled):
                with self.pool.connection() as conn:
                    conn.execute("TRUNCATE extracts")
                openrouter = self.no_email_client()
                _summary, error = self.resume(self.queued_run(lookup_enabled=enabled), openrouter)
                self.assertIsNone(error)
                self.assertEqual(openrouter.completions.lookup_calls, lookups)

    def test_prompt_change_of_a_resumed_run(self):
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A])
        self.save_answer(URL_A, EXPERT_A, prompt_version="an older prompt")
        for change, prompts in (("keep", 0), ("redo", 1)):
            with self.subTest(change=change):
                openrouter = FakeOpenRouter()
                _summary, error = self.resume(self.queued_run(prompt_change=change), openrouter)
                self.assertIsNone(error)
                self.assertEqual(len(openrouter.completions.extract_prompts), prompts)

    def test_resume_limit_is_the_one_given(self):
        summary, error = self.resume(self.queued_run(), FakeOpenRouter(), max_cost=READ_COST)

        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 1)

    def test_resume_puts_the_rows_of_a_dead_process_back(self):
        run_id = self.queued_run()
        _job, error = claim_job(self.pool, run_id)
        self.assertIsNone(error)

        summary, error = self.resume(run_id, FakeOpenRouter())

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(summary["jobs_left"], 0)

    def test_resume_with_another_expert_is_refused(self):
        _summary, error = self.resume(self.queued_run(), FakeOpenRouter(), expert=EXPERT_A)

        self.assertTrue(error.startswith("resume:"), error)

    def test_either_version_alone_warns(self):
        for setting in ("reader_version", "match_version"):
            with self.subTest(setting=setting), self.assertLogs(level="WARNING") as captured:
                _summary, error = self.resume(self.queued_run(**{setting: "older"}), FakeOpenRouter())
            self.assertIsNone(error)
            self.assertIn("read and matched again", "\n".join(captured.output))

    def test_no_warning_when_the_versions_are_the_same(self):
        with self.assertLogs(level="INFO") as captured:
            _summary, error = self.resume(self.queued_run(), FakeOpenRouter())
        self.assertIsNone(error)
        self.assertNotIn("read and matched again", "\n".join(captured.output))

    def test_tab_rows_and_output_tab_are_the_ones_given(self):
        table = [["Complaint Link", "Case"]] + [[f"https://example.com/{n}.pdf", "c"] for n in range(2, 8)]
        service = FakeService({SHEET_ID: {"First": [["Complaint Link"]], "Second": table}})

        with patch("enrichment.match_pipeline.runner.run_workers", return_value=({}, None)) as workers:
            _summary, error = run_match_pipeline(
                self.pool, service, None, None, SHEET_LINK, "Second", "Mine", 4, 2, False, "keep", False,
                1.5, 3, make_session=lambda: None,
            )

        self.assertIsNone(error)
        run_id = workers.call_args.args[5]
        run, _error = get_run(self.pool, run_id)
        self.assertEqual((run["input_tab"], run["output_tab"]), ("Second", "Mine"))
        jobs, _error = run_jobs(self.pool, run_id)
        self.assertEqual([job["input_row"]["row_index"] for job in jobs], [4, 5])
        self.assertEqual(workers.call_args.args[6], 3)
        self.assertEqual(workers.call_args.args[9], 1.5)
        self.assertEqual((run["settings"]["workers"], run["settings"]["max_cost"]), (3, 1.5))

    def test_input_tab_as_output_tab_is_refused(self):
        _summary, error = run_match_pipeline(
            self.pool, self.service(self.tab()), None, None, SHEET_LINK, INPUT_TAB, INPUT_TAB, 2, None, False,
            "stop", True, None, 1, make_session=lambda: None,
        )
        self.assertIn("input and output tab are both", error)

    def test_dry_run_plan_uses_what_was_given(self):
        self.save_reading(URL_A)
        self.save_match(URL_A, [EXPERT_A, EXPERT_B])
        self.save_answer(URL_A, EXPERT_A, prompt_version="an older prompt")
        self.save_answer(URL_A, EXPERT_B, extract={
            "attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None, "phone": "", "address": ""}],
            "expert_fit": "strong_fit",
        })
        self.save_answer(URL_A, "an_expert_nobody_matches_to", prompt_version="whatever")
        table = [["Complaint Link", "Case"], [URL_A, "a"], [URL_A, "again"]]

        redo, error = self.run_pipeline(table, prompt_change="redo", lookup_enabled=True, dry_run=True)
        self.assertIsNone(error)
        keep, error = self.run_pipeline(table, prompt_change="keep", lookup_enabled=False, dry_run=True)
        self.assertIsNone(error)

        self.assertEqual((redo["repeats"], redo["answers saved"], redo["answers to buy"], redo["lookups owed"]),
                         (1, 1, 1, 1))
        self.assertEqual((keep["answers saved"], keep["answers to buy"], keep["lookups owed"]), (2, 0, 0))
        self.assertEqual(keep["answers with an older prompt"], 1)

    def test_saved_reading_on_a_host_without_pdfs_is_not_counted_twice(self):
        self.save_reading(FORMSITE_URL)

        plan, error = match_plan(self.pool, [row(FORMSITE_URL)], self.setup)

        self.assertIsNone(error)
        self.assertEqual((plan["no pdf"], plan["to read"], plan["to match"]), (0, 0, 1))


class TestWholeMatchRun(MatchPipelineTestCase):
    """The whole way through main's own functions, with only the PDF text, the AI and Jev replaced."""

    def setUp(self):
        super().setUp()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def exported_table(self, service: FakeService, run_id: int) -> list[list]:
        tab = f"Output run {run_id}"
        rows = service.sheets[SHEET_ID].get(tab)
        self.assertIsNotNone(rows, f"no tab {tab}")
        return rows

    def table_cell(self, header: list[str], row: list[str], column: str) -> str:
        return row[header.index(column)]

    def test_a_tab_with_a_match_a_nobody_fits_a_formsite_link_and_a_repeat(self):
        rows = [
            ["Complaint Link", "Case"],
            [URL_A, "matched"],
            [URL_B, "nobody fits"],
            [FORMSITE_URL, "formsite"],
            [f"  {URL_A} ", "a repeat"],
        ]
        service = self.service(rows)
        openrouter = FakeOpenRouter()

        summary, error = main.run_match_pipeline(
            self.pool, service, None, openrouter, SHEET_LINK, None, None, 2, None, False, "stop",
            False, None, 1,
        )
        self.assertIsNone(error)
        exported = main.export_after_run(service, self.pool, summary, self.tmp_dir.name)
        self.assertIsNotNone(exported)

        table = self.exported_table(service, summary["run_id"])
        header, body = table[0], table[1:]
        job_costs = self.rows("SELECT coalesce(sum(cost), 0) FROM jobs WHERE run_id = %s",
                              (summary["run_id"],))[0][0]
        step_costs = self.rows("SELECT coalesce(sum(cost), 0) FROM job_steps WHERE run_id = %s",
                               (summary["run_id"],))[0][0]

        # Changed on purpose 2026-12-13: the formsite link has no PDF, so its row is not in the tab
        self.assertEqual(len(body), 2)
        self.assertEqual([row[0] for row in body], [2, 3])
        formsite_rows = self.rows("SELECT output_rows FROM jobs WHERE run_id = %s AND input_row->>'row_index' = '4'",
                                  (summary["run_id"],))
        self.assertTrue(formsite_rows[0][0][0]["download_error"].startswith("strip:"))
        self.assertIn("match_rank", header)
        self.assertIn("attorney_side", header)
        self.assertGreater(header.index("match_rank"), header.index("email_check"))
        matched = body[0]
        self.assertEqual(self.table_cell(header, matched, "expert"), EXPERT_A)
        self.assertEqual(self.table_cell(header, matched, "match_rank"), 1)
        self.assertEqual(self.table_cell(header, matched, "match_fit"), "strong_fit")
        nobody = body[1]
        self.assertEqual(self.table_cell(header, nobody, "expert"), "")
        self.assertEqual(self.table_cell(header, nobody, "match_rank"), "none")
        self.assertEqual(self.table_cell(header, nobody, "attorney_last_name"), "Ruiz")
        self.assertEqual(self.table_cell(header, nobody, "attorney_side"), "plaintiff")
        self.assertAlmostEqual(float(job_costs), float(step_costs), places=6)
        self.assertAlmostEqual(float(job_costs), summary["cost_usd"], places=4)

    def test_a_stopped_run_resumed_then_one_failed_expert_retried(self):
        rows = [["Complaint Link", "Case"], [URL_A, "matched"], [URL_B, "nobody fits"]]
        service = self.service(rows)
        openrouter = FakeOpenRouter()
        self.high_for.clear()
        self.high_for.update({URL_A: [EXPERT_A, EXPERT_B]})
        first_prompt = self.setup["prompts_by_expert"][EXPERT_A]["expert"].splitlines()[0]
        failed_prompt = self.setup["prompts_by_expert"][EXPERT_B]["expert"].splitlines()[0]
        openrouter.completions.fail_experts = [failed_prompt]

        summary, error = main.run_match_pipeline(
            self.pool, service, None, openrouter, SHEET_LINK, None, None, 2, None, False, "stop",
            False, READ_COST, 1,
        )
        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 1)
        run_id = summary["run_id"]
        self.assertEqual(len(openrouter.completions.extract_prompts), 2)
        after_first = list(openrouter.completions.extract_prompts)

        openrouter.completions.fail_experts = []
        resumed, error = main.resume_existing_run(
            self.pool, service, None, openrouter, run_id, None, 1, None, self.tmp_dir.name,
        )
        resumed, error = main.finish_resumed_run(
            service, self.pool, resumed, error, self.tmp_dir.name,
        )
        self.assertIsNone(error)
        self.assertEqual(resumed["jobs_left"], 0)
        self.assertEqual(openrouter.completions.extract_prompts, after_first)

        _retried, error = main.retry_failed_run(
            service, self.pool, None, openrouter, run_id, 1, None, False, self.tmp_dir.name,
        )
        self.assertIsNone(error)
        self.assertEqual(len(openrouter.completions.extract_prompts), 3)
        new_prompts = openrouter.completions.extract_prompts[2:]
        self.assertEqual(len(new_prompts), 1)
        self.assertIn(failed_prompt, new_prompts[0])
        self.assertNotIn(first_prompt, new_prompts[0])
        self.assertEqual(openrouter.completions.reader_calls, 2)

        job_costs = self.rows("SELECT coalesce(sum(cost), 0) FROM jobs WHERE run_id = %s",
                              (run_id,))[0][0]
        step_costs = self.rows("SELECT coalesce(sum(cost), 0) FROM job_steps WHERE run_id = %s",
                               (run_id,))[0][0]
        self.assertAlmostEqual(float(job_costs), float(step_costs), places=6)

        table = self.exported_table(service, run_id)
        header, body = table[0], table[1:]
        self.assertEqual(len(body), 3)
        experts = {row[header.index("expert")] for row in body}
        self.assertEqual(experts, {EXPERT_A, EXPERT_B, ""})
        self.assertEqual(sum(1 for row in body if row[header.index("expert")] == EXPERT_A), 1)


if __name__ == "__main__":
    unittest.main()
