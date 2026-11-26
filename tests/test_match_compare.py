import os
import unittest
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import JEV_MAX_MATCHES, JEV_MODEL, MATCH_MAX_MATCHES, MATCH_MODEL
from enrichment.db import apply_schema
from enrichment.jev_match import jev_version
from enrichment.match_compare import compare_engines
from enrichment.match_thresholds import threshold_table
from enrichment.matchmaker import match_version
from enrichment.store import save_match

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_X = "expert-x"

PROMPTS = {
    "system": "Experts:\n{{profiles}}\nAt most {{max_matches}}.",
    "user": "<<<SUMMARY\n{{summary}}\nSUMMARY>>>",
}

JEV_QUESTION = {
    "instructions": "Field: {{specialty}}\nAccepts: {{accepts}}\nRejects: {{rejects}}",
    "levels": ["0 not the field", "1 a smaller part", "2 central"],
}


def profile(specialty: str, accepts: list) -> dict:
    return {
        "specialty": specialty,
        "group": "engineering",
        "accepts": accepts,
        "rejects": [],
        "draft": True,
    }


PROFILES = {
    EXPERT_A: profile("Forklift safety", ["forklift tip-over"]),
    EXPERT_B: profile("Dog behavior", ["dog bites"]),
}


def case(url: str, judged: dict) -> dict:
    return {"url": url, "summary": "A made-up summary.", "judged": judged}


def sample(number: int = 3) -> list[dict]:
    return [
        case(f"https://example.com/{index}.pdf", {EXPERT_A: "strong_fit"})
        for index in range(number)
    ]


def deepseek_entry(url: str, version: str) -> dict:
    return {
        "url": url,
        "version": version,
        "matches": [{"expert": EXPERT_A, "fit": "strong_fit", "confidence": 90, "reason": ""}],
        "dropped": {"unknown_expert": 0, "bad_fit": 0, "repeated": 0},
        "cost": 0.002,
        "provider": "CoreWeave",
        "tokens_in": 1,
        "tokens_out": 1,
        "tokens_reasoning": 0,
        "seconds": 1.0,
        "raw": None,
    }


def jev_entry(url: str, version: str) -> dict:
    return {
        "url": url,
        "version": version,
        "matches": [],
        "dropped": {"unknown_expert": 0, "bad_fit": 0, "repeated": 0},
        "cost": 0.0006,
        "provider": "TypeSafe",
        "tokens_in": 1,
        "tokens_out": 1,
        "tokens_reasoning": 0,
        "seconds": 1.0,
        "raw": {
            "scores": {EXPERT_A: [0.1, 0.2, 0.7]},
            "unknown": [],
        },
    }


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestCompareEngines(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)
        self.deepseek_version = match_version(PROMPTS, PROFILES, MATCH_MODEL, MATCH_MAX_MATCHES)
        self.jev_version = jev_version(PROFILES, JEV_QUESTION, JEV_MODEL)

    def tearDown(self):
        self.pool.close()

    def test_expert_jev_could_not_score_is_in_no_jev_rate(self):
        cases = sample(1)
        save_match(self.pool, deepseek_entry(cases[0]["url"], self.deepseek_version))
        entry = jev_entry(cases[0]["url"], self.jev_version)
        entry["raw"] = {"scores": {EXPERT_B: [0.1, 0.2, 0.7]}, "unknown": [EXPERT_A]}
        save_match(self.pool, entry)

        result, error = compare_engines(
            self.pool, cases, self.deepseek_version, self.jev_version, PROFILES, 0.5, 0.5, JEV_MAX_MATCHES,
        )

        self.assertIsNone(error)
        self.assertEqual(result["jev"]["overall"]["strong_found"]["total"], 0)
        self.assertEqual(result["deepseek"]["overall"]["strong_found"]["count"], 1)

    def test_compare_uses_only_cases_both_answered(self):
        cases = sample(3)
        save_match(self.pool, deepseek_entry(cases[0]["url"], self.deepseek_version))
        save_match(self.pool, jev_entry(cases[0]["url"], self.jev_version))
        save_match(self.pool, deepseek_entry(cases[1]["url"], self.deepseek_version))
        save_match(self.pool, jev_entry(cases[1]["url"], self.jev_version))
        save_match(self.pool, deepseek_entry(cases[2]["url"], self.deepseek_version))

        result, error = compare_engines(
            self.pool, cases, self.deepseek_version, self.jev_version, PROFILES,
            0.5, 0.5, JEV_MAX_MATCHES,
        )

        self.assertIsNone(error)
        self.assertEqual(result["cases"], 2)
        self.assertEqual(result["deepseek"]["cases"], 2)
        self.assertEqual(result["jev"]["cases"], 2)
        self.assertEqual(result["baseline"]["cases"], 2)

    def test_compare_reports_both_engines_and_the_baseline(self):
        cases = sample(2)
        for entry in cases:
            save_match(self.pool, deepseek_entry(entry["url"], self.deepseek_version))
            save_match(self.pool, jev_entry(entry["url"], self.jev_version))

        result, error = compare_engines(
            self.pool, cases, self.deepseek_version, self.jev_version, PROFILES,
            0.5, 0.5, JEV_MAX_MATCHES,
        )

        self.assertIsNone(error)
        self.assertIn("DeepSeek:", result["report"])
        self.assertIn("Jev:", result["report"])
        self.assertIn("Baseline:", result["report"])
        self.assertEqual(result["jev"]["overall"]["strong_found"]["count"], 2)

    def test_compare_skips_apart_entries_for_both_engines(self):
        cases = sample(1)
        url = cases[0]["url"]
        deepseek = deepseek_entry(url, self.deepseek_version)
        deepseek["matches"] = [
            {"expert": EXPERT_X, "fit": "strong_fit", "confidence": 90, "reason": ""},
            {"expert": EXPERT_A, "fit": "strong_fit", "confidence": 90, "reason": ""},
        ]
        save_match(self.pool, deepseek)
        jev = jev_entry(url, self.jev_version)
        jev["raw"] = {"scores": {EXPERT_X: [0.1, 0.1, 0.8], EXPERT_A: [0.1, 0.2, 0.7]},
                      "unknown": []}
        save_match(self.pool, jev)

        with patch("enrichment.match_compare.MATCH_APART", {EXPERT_X: 0.5}):
            result, error = compare_engines(
                self.pool, cases, self.deepseek_version, self.jev_version, PROFILES,
                0.5, 0.5, JEV_MAX_MATCHES,
            )

        self.assertIsNone(error)
        self.assertEqual(result["deepseek"]["overall"]["rank_first"]["count"], 1)
        self.assertEqual(result["jev"]["overall"]["rank_first"]["count"], 1)

    def test_compare_uses_the_own_cutoff_of_an_apart_expert(self):
        cases = sample(1)
        url = cases[0]["url"]
        save_match(self.pool, deepseek_entry(url, self.deepseek_version))
        jev = jev_entry(url, self.jev_version)
        jev["raw"] = {"scores": {EXPERT_X: [0.1, 0.1, 0.8], EXPERT_A: [0.1, 0.2, 0.7]},
                      "unknown": []}
        save_match(self.pool, jev)

        for cutoff, expected in ((0.5, 2.0), (0.95, 1.0)):
            with self.subTest(cutoff=cutoff), \
                    patch("enrichment.match_compare.MATCH_APART", {EXPERT_X: cutoff}):
                result, error = compare_engines(
                    self.pool, cases, self.deepseek_version, self.jev_version, PROFILES,
                    0.5, 0.5, JEV_MAX_MATCHES,
                )

                self.assertIsNone(error)
                self.assertEqual(result["jev"]["overall"]["average_predictions"], expected)

    def test_compare_and_thresholds_call_nothing(self):
        cases = sample(2)
        for entry in cases:
            save_match(self.pool, deepseek_entry(entry["url"], self.deepseek_version))
            save_match(self.pool, jev_entry(entry["url"], self.jev_version))
        entries = {
            entry["url"]: jev_entry(entry["url"], "any")["raw"]
            for entry in cases
        }

        with patch("enrichment.decisions.ask_decisions",
                   side_effect=AssertionError("a free command must not call the API")):
            compared, error = compare_engines(
                self.pool, cases, self.deepseek_version, self.jev_version, PROFILES,
                0.5, 0.5, JEV_MAX_MATCHES,
            )
            table = threshold_table(cases, entries, JEV_MAX_MATCHES)

        self.assertIsNone(error)
        self.assertEqual(compared["cases"], 2)
        self.assertEqual(table["cases"], 2)


if __name__ == "__main__":
    unittest.main()
