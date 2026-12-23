import json
import os
import threading
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import (
    ESTIMATED_COST_PER_SCREENING,
    ESTIMATED_COST_PER_THIN_SCREENING,
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    SCREENING_CATEGORIES,
    SCREENING_MAX_TOKENS,
    SCREENING_MODEL,
)
from enrichment.db import apply_schema
from enrichment.screening_run import (
    category_for_title,
    load_screening_prompts,
    plan_screening,
    run_screening,
)
from enrichment.screening_store import load_screenings, save_screening

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

DROP_TABLES = ("DROP TABLE IF EXISTS screenings, spending_reservations, spending_limits, tool_costs, "
               "job_steps, jobs, runs CASCADE")

PROMPTS = {"system": "SHARED", "category": "GUIDANCE", "version": "v1"}
META = {"provider": "CoreWeave", "tokens_in": 1200, "tokens_out": 700, "tokens_reasoning": 500}


def row(number: int) -> dict:
    return {
        "row_index": number, "Radar Link": f"https://radar.example.com/{number}",
        "Complaint Link": f"https://example.com/{number}.pdf", "Case Name": f"Case {number}",
        "Case Type": "Employment", "Summary": "A cook alleges unpaid overtime.", "Claims": "Wage",
        "Nature of Suit": "", "Practice Area": "Labor", "Industry": "Food", "kind": "individual_wage",
        "Plaintiff Attorney": "Jane Roe",
    }


def skip_reply(reason: str = "Routine.") -> str:
    return json.dumps({"decision": "SKIP", "reason": reason})


class TestLoadPrompts(unittest.TestCase):

    def test_shipped_prompts_load_for_the_category(self):
        prompts, error = load_screening_prompts("employment_wages")

        self.assertIsNone(error)
        self.assertIn("Apply three gates", prompts["system"])
        self.assertIn("reject-first approach", prompts["category"])
        self.assertTrue(prompts["version"])

    def test_every_shipped_category_has_its_own_version(self):
        versions = set()
        for category in SCREENING_CATEGORIES.values():
            prompts, error = load_screening_prompts(category)
            self.assertIsNone(error, category)
            versions.add(prompts["version"])

        self.assertEqual(len(versions), 9)

    def test_each_category_of_the_job_board_names_its_own_prompt(self):
        self.assertEqual(category_for_title("EWG - IP and Digital Evidence - Combined - 2025-12-19 to 2026-12-18"),
                         ("ip_digital_evidence", None))
        self.assertEqual(category_for_title("EWG - Commercial and Professional Liability"),
                         ("commercial_professional_liability", None))
        self.assertEqual(category_for_title("EWG - Employment and Wages - Combined"), ("employment_wages", None))
        category, error = category_for_title("EWG - Gardening")
        self.assertIsNone(category)
        self.assertIn("Gardening", error)

    def test_unknown_category_is_an_error_that_names_it(self):
        for category in ("nothing", "system", "../reader"):
            with self.subTest(category=category):
                prompts, error = load_screening_prompts(category)
                self.assertIsNone(prompts)
                self.assertIn(category, error)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunScreening(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=4, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        self.calls = []
        self.lock = threading.Lock()

    def run_rows(self, rows, replies=None, prompts=PROMPTS, max_cost=1.0, workers=1, cost=0.002, retry_held=False):
        def chat(client, model, messages, **kwargs):
            with self.lock:
                self.calls.append((client, model, messages, kwargs))
                index = len(self.calls) - 1
            reply = skip_reply() if replies is None else replies[index]
            if isinstance(reply, tuple):
                return None, reply[1], dict(META), reply[0]
            return reply, cost, dict(META), None

        with patch("enrichment.screening_run.chat", chat):
            return run_screening(self.pool, "client", prompts, "employment_wages", rows, workers, max_cost,
                                 retry_held=retry_held)

    def sql(self, text):
        with self.pool.connection() as conn:
            return conn.execute(text).fetchall()

    def stored(self):
        entries, error = load_screenings(self.pool, "employment_wages")
        self.assertIsNone(error)
        return entries

    def test_the_call_uses_the_allowed_providers_json_mode_and_the_limit(self):
        self.run_rows([row(2)])

        client, model, messages, kwargs = self.calls[0]
        self.assertEqual((client, model), ("client", SCREENING_MODEL))
        self.assertEqual(messages[0]["content"], "SHARED\n\nGUIDANCE")
        self.assertIn("Case 2", messages[1]["content"])
        self.assertEqual(kwargs, {"json_mode": True, "provider": EXTRACT_PROVIDER,
                                  "provider_names": EXTRACT_PROVIDER_NAMES,
                                  "max_tokens": SCREENING_MAX_TOKENS})

    def test_result_row_kind_and_cost_are_saved(self):
        stats, error = self.run_rows([row(2)])

        self.assertIsNone(error)
        self.assertEqual((stats["asked"], stats["held"], stats["failures"]), (1, 0, 0))
        self.assertAlmostEqual(stats["cost"], 0.002)
        entry = self.stored()[0]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["version"], "v1")
        self.assertEqual(entry["kind"], "individual_wage")
        self.assertEqual(entry["result"]["decision"], "SKIP")
        self.assertEqual(entry["row"]["Case Name"], "Case 2")
        self.assertNotIn("Plaintiff Attorney", entry["row"])
        self.assertEqual(self.sql("SELECT provider, tokens_in, tokens_out, tokens_reasoning FROM screenings"),
                         [("CoreWeave", 1200, 700, 500)])
        self.assertEqual([(tool, float(cost), ok) for tool, cost, ok in
                          self.sql("SELECT tool, cost, ok FROM tool_costs")], [("screening", 0.002, True)])
        self.assertEqual(self.sql("SELECT count(*) FROM spending_reservations"), [(0,)])

    def test_malformed_answer_is_held_with_its_raw_text_and_never_paid_again(self):
        stats, _ = self.run_rows([row(2), row(3)], replies=["not json", '{"decision": "MAYBE"}'])

        self.assertEqual((stats["asked"], stats["held"]), (2, 2))
        entries = self.stored()
        self.assertEqual([entry["status"] for entry in entries], ["held", "held"])
        self.assertEqual(entries[0]["raw_reply"], "not json")
        self.assertTrue(entries[0]["error"].startswith("parse: "))
        self.assertTrue(entries[1]["error"].startswith("validate: "))
        self.assertIsNone(entries[0]["result"])

        stats, _ = self.run_rows([row(2), row(3)])
        self.assertEqual((stats["asked"], stats["stored"]), (0, 2))

    def test_retry_held_asks_only_the_held_answers_again_and_replaces_them(self):
        self.run_rows([row(2), row(3)], replies=[skip_reply(), '{"type": "json_object"}'])

        stats, error = self.run_rows([row(2), row(3)], replies=[None, None, skip_reply("Fixed.")], retry_held=True)

        self.assertIsNone(error)
        self.assertEqual((stats["asked"], stats["stored"], stats["held"]), (1, 1, 0))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("Case 3", self.calls[2][2][1]["content"])
        self.assertEqual([(entry["status"], entry["result"]["reason"]) for entry in self.stored()],
                         [("ok", "Routine."), ("ok", "Fixed.")])

    def test_held_answer_of_an_older_prompt_is_asked_once_like_any_older_answer(self):
        self.run_rows([row(2)], replies=["not json"])

        stats, _ = self.run_rows([row(2)], prompts=dict(PROMPTS, version="v2"), retry_held=True)

        self.assertEqual((stats["asked"], stats["stored"]), (1, 0))

    def test_answer_with_characters_the_database_refuses_is_still_saved(self):
        bad = json.dumps({"decision": "SKIP", "reason": "Rou\x00tine \ud83d."})

        stats, _ = self.run_rows([row(2), row(3)], replies=[bad, "not \x00 json \ud83d"])

        self.assertEqual((stats["asked"], stats["held"], stats["failures"]), (2, 1, 0))
        entries = self.stored()
        self.assertEqual(entries[0]["result"]["reason"], "Routine ?.")
        self.assertEqual(entries[1]["raw_reply"], "not  json ?")

    def test_failed_call_is_not_saved_so_the_next_run_asks_again(self):
        stats, _ = self.run_rows([row(2)], replies=[("Connection error", 0.0)])

        self.assertEqual((stats["failures"], stats["asked"]), (1, 0))
        self.assertEqual(stats["errors"], ["llm: Connection error"])
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.sql("SELECT count(*) FROM spending_reservations"), [(0,)])

    def test_failed_call_that_was_billed_counts(self):
        stats, _ = self.run_rows([row(2)], replies=[("stopped at the limit", 0.01)])

        self.assertAlmostEqual(stats["cost"], 0.01)
        self.assertEqual(self.sql("SELECT ok FROM tool_costs"), [(False,)])

    def test_rerun_is_free_and_a_changed_prompt_updates_the_same_result(self):
        self.run_rows([row(2)])
        self.run_rows([row(2)])
        self.assertEqual(len(self.calls), 1)

        self.run_rows([row(2)], replies=[None, skip_reply("Changed.")], prompts=dict(PROMPTS, version="v2"))

        entries = self.stored()
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["version"], entries[0]["result"]["reason"]), ("v2", "Changed."))

    def test_same_link_in_two_categories_is_two_results(self):
        self.run_rows([row(2)])
        entry = dict(self.stored()[0], category="other_category", cost=0.0, provider="", tokens_in=0,
                     tokens_out=0, tokens_reasoning=0, seconds=0.0)

        self.assertIsNone(save_screening(self.pool, entry)[1])

        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM screenings"), [(2,)])

    def test_cost_limit_stops_before_the_next_call_could_pass_it(self):
        rows = [row(number) for number in range(2, 12)]

        stats, _ = self.run_rows(rows, max_cost=0.0075)

        self.assertEqual(len(self.calls), 3)  # 0.006 spent, a fourth call could reach 0.008
        self.assertTrue(stats["stopped_early"])
        self.assertEqual(stats["stopped_by"], "max_cost")

    def test_calls_in_flight_count_before_any_cost_is_known(self):
        rows = [row(number) for number in range(2, 40)]

        stats, _ = self.run_rows(rows, max_cost=ESTIMATED_COST_PER_SCREENING * 4.5, workers=4,
                                 cost=ESTIMATED_COST_PER_SCREENING)

        self.assertLessEqual(stats["cost"], ESTIMATED_COST_PER_SCREENING * 4.5)
        self.assertTrue(stats["stopped_early"])

    def test_first_calls_are_held_back_at_the_estimate_while_none_has_finished(self):
        started = []
        release = threading.Event()

        def chat(client, model, messages, **kwargs):
            with self.lock:
                started.append(1)
                if len(started) > 2:
                    release.set()  # a third call started: the test fails without waiting
            release.wait(0.5)
            return skip_reply(), ESTIMATED_COST_PER_SCREENING, dict(META), None

        with patch("enrichment.screening_run.chat", chat):
            run_screening(self.pool, "client", PROMPTS, "employment_wages",
                          [row(number) for number in range(2, 10)], 4, ESTIMATED_COST_PER_SCREENING * 2.5)

        self.assertEqual(len(started), 2)

    def test_month_at_its_stop_amount_starts_nothing(self):
        with self.pool.connection() as conn:
            conn.execute("UPDATE spending_limits SET alert_usd = 0, stop_usd = 0")

        stats, _ = self.run_rows([row(2), row(3)])

        self.assertEqual(self.calls, [])
        self.assertTrue(stats["stopped_early"])
        self.assertEqual(stats["stopped_by"], "month")

    def test_every_row_is_asked_once_with_several_workers(self):
        rows = [row(number) for number in range(2, 32)]

        stats, _ = self.run_rows(rows, workers=4)

        self.assertEqual(stats["asked"], 30)
        self.assertEqual(len(self.stored()), 30)
        self.assertFalse(stats["stopped_early"])

    def test_progress_is_logged_every_so_many_rows(self):
        rows = [row(number) for number in range(2, 7)]
        with patch("enrichment.screening_run.SCREENING_PROGRESS_EVERY", 2), self.assertLogs(level="INFO") as logs:
            self.run_rows(rows)

        progress = [line for line in logs.output if "screened" in line]
        self.assertEqual(len(progress), 2)
        self.assertIn("screened 2 of 5", progress[0])
        self.assertIn("screened 4 of 5", progress[1])
        self.assertIn("$0.0080", progress[1])

    def test_plan_counts_without_calling_or_writing(self):
        self.run_rows([row(2)])
        before = self.sql("SELECT count(*) FROM tool_costs")

        plan, error = plan_screening(self.pool, "employment_wages", "v1", [row(2), row(3), row(4)])

        self.assertIsNone(error)
        self.assertEqual((plan["rows"], plan["stored"], plan["to_ask"]), (3, 1, 2))
        self.assertAlmostEqual(plan["estimate"], 2 * ESTIMATED_COST_PER_SCREENING)
        self.assertEqual(self.sql("SELECT count(*) FROM tool_costs"), before)
        self.assertEqual(plan_screening(self.pool, "employment_wages", "v2", [row(2)])[0]["to_ask"], 1)

    def test_plan_with_retry_held_counts_held_answers_as_to_ask(self):
        self.run_rows([row(2), row(3)], replies=[skip_reply(), "not json"])

        plan, error = plan_screening(self.pool, "employment_wages", "v1", [row(2), row(3)], retry_held=True)

        self.assertIsNone(error)
        self.assertEqual((plan["stored"], plan["to_ask"]), (1, 1))
        self.assertAlmostEqual(plan["estimate"], ESTIMATED_COST_PER_SCREENING)
        self.assertEqual(plan_screening(self.pool, "employment_wages", "v1", [row(2), row(3)])[0]["to_ask"], 0)

    def test_plan_prices_a_row_without_a_summary_lower(self):
        thin = {**row(3), "Summary": "  "}

        plan, error = plan_screening(self.pool, "employment_wages", "v1", [row(2), thin])

        self.assertIsNone(error)
        self.assertAlmostEqual(plan["estimate"], ESTIMATED_COST_PER_SCREENING + ESTIMATED_COST_PER_THIN_SCREENING)
        self.assertLess(ESTIMATED_COST_PER_THIN_SCREENING, ESTIMATED_COST_PER_SCREENING)


if __name__ == "__main__":
    unittest.main()
