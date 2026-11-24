import csv
import hashlib
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.match_run import evaluate_both, run_ai_eval, write_misses
from enrichment.matchmaker import match_version
from enrichment.store import load_match, save_match

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"

PROMPTS = {
    "system": "Experts:\n{{profiles}}\nAt most {{max_matches}}.",
    "user": "<<<SUMMARY\n{{summary}}\nSUMMARY>>>",
}


def profile(specialty: str, accepts: list, rejects: list | None = None) -> dict:
    return {
        "specialty": specialty,
        "group": "engineering",
        "accepts": accepts,
        "rejects": rejects or [],
        "draft": True,
    }


PROFILES = {
    EXPERT_A: profile("Forklift safety", ["forklift tip-over", "industrial equipment"]),
    EXPERT_B: profile("Dog behavior", ["dog bites", "animal handling"]),
    EXPERT_C: profile("Retail safety", ["store aisle", "slip and fall"]),
}


def case(url: str, judged: dict, summary: str = "A made-up summary.") -> dict:
    return {"url": url, "summary": summary, "judged": judged}


class FakeCompletions:

    def __init__(self, content: str, cost: float = 0.002):
        self.content = content
        self.cost = cost
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs["messages"][1]["content"])
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=self.content),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(
                cost=self.cost,
                prompt_tokens=10,
                completion_tokens=20,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            ),
            provider="CoreWeave",
        )


def fake_client(content: str = '{"matches": []}', cost: float = 0.002) -> SimpleNamespace:
    return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(content, cost)))


def sample(number: int = 4) -> list[dict]:
    return [
        case(f"https://example.com/{index}.pdf", {EXPERT_A: "strong_fit"}, summary=f"case-{index}")
        for index in range(number)
    ]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunAiEval(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)
        self.version = match_version(PROMPTS, PROFILES)
        # A test run must never overwrite the misses file of a real test
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.misses_path = os.path.join(folder.name, "misses.csv")
        patcher = patch("enrichment.match_run.MATCH_MISSES_PATH", self.misses_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def test_dry_run_calls_nothing(self):
        cases = sample(2)
        save_match(self.pool, {
            "url": cases[0]["url"],
            "version": self.version,
            "matches": [],
            "dropped": {"unknown_expert": 0, "bad_fit": 0, "repeated": 0},
            "cost": 0.002,
            "provider": "CoreWeave",
            "tokens_in": 1,
            "tokens_out": 1,
            "tokens_reasoning": 0,
            "seconds": 1.0,
        })
        client = fake_client()

        result, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=2, max_cost=1.0, dry_run=True,
        )

        self.assertIsNone(error)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["cases"], 2)
        self.assertEqual(result["stored"], 1)
        self.assertEqual(result["to_ask"], 1)
        self.assertEqual(client.chat.completions.calls, [])

    def test_max_cost_stops_and_the_second_run_continues(self):
        cases = sample(4)
        client = fake_client()

        first, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=1, max_cost=0.003,
        )
        self.assertIsNone(error)
        self.assertEqual(len(client.chat.completions.calls), 2)
        self.assertTrue(first["stats"]["stopped_early"])

        second, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=1, max_cost=1.0,
        )
        self.assertIsNone(error)
        self.assertEqual(len(client.chat.completions.calls), 4)
        self.assertEqual(len(set(client.chat.completions.calls)), 4)
        self.assertFalse(second["stats"]["stopped_early"])

    def test_stored_case_is_not_asked_again(self):
        cases = sample(3)
        client = fake_client()

        _first, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=2, max_cost=None,
        )
        self.assertIsNone(error)
        self.assertEqual(len(client.chat.completions.calls), 3)

        second, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=2, max_cost=None,
        )
        self.assertIsNone(error)
        self.assertEqual(len(client.chat.completions.calls), 3)
        self.assertEqual(second["stats"]["stored"], 3)

    def test_failed_call_is_not_stored(self):
        cases = sample(1)
        client = fake_client('{"foo": 1}')

        result, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=1, max_cost=None,
        )

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["failures"], 1)
        entry, error = load_match(self.pool, cases[0]["url"], self.version)
        self.assertIsNone(error)
        self.assertIsNone(entry)

    def test_unanswered_cases_count_in_no_rate(self):
        # Two of four are asked before the limit: the other two are unknown, not missed
        cases = sample(4)
        answer = '{"matches": [{"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "x"}]}'

        result, error = run_ai_eval(
            self.pool, fake_client(answer), PROMPTS, PROFILES, cases, self.version, workers=1, max_cost=0.003,
        )

        self.assertIsNone(error)
        self.assertEqual(result["ai"]["cases"], 2)
        self.assertEqual(result["baseline"]["cases"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["count"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 2)
        self.assertEqual(result["stats"]["misses"], 0)
        self.assertIn("2 of 4 cases answered", result["report"])

    def test_failed_cases_count_in_no_rate_and_their_kind_is_reported(self):
        result, error = run_ai_eval(
            self.pool, fake_client('{"foo": 1}'), PROMPTS, PROFILES, sample(2), self.version, workers=1, max_cost=1.0,
        )

        self.assertIsNone(error)
        self.assertEqual(result["ai"]["cases"], 0)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 0)
        self.assertIn("2 x match: matches is missing or not a list", result["report"])

    def test_cost_per_case_counts_only_the_cases_asked_now(self):
        cases = sample(4)
        run_ai_eval(self.pool, fake_client(), PROMPTS, PROFILES, cases[:3], self.version, workers=1, max_cost=1.0)

        result, error = run_ai_eval(
            self.pool, fake_client(), PROMPTS, PROFILES, cases, self.version, workers=1, max_cost=1.0,
        )

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["asked"], 1)
        self.assertAlmostEqual(result["stats"]["cost_per_case"], 0.002)

    def test_stored_answers_are_evaluated_too(self):
        answer = '{"matches": [{"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "x"}]}'
        cases = sample(2)
        run_ai_eval(self.pool, fake_client(answer), PROMPTS, PROFILES, cases, self.version, workers=1, max_cost=1.0)

        result, error = run_ai_eval(
            self.pool, fake_client("not asked"), PROMPTS, PROFILES, cases, self.version, workers=1, max_cost=1.0,
        )

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["stored"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["count"], 2)

    def test_failed_calls_count_towards_the_limit(self):
        client = fake_client('{"foo": 1}')

        result, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, sample(10), self.version, workers=1, max_cost=0.003,
        )

        self.assertIsNone(error)
        self.assertEqual(len(client.chat.completions.calls), 2)
        self.assertTrue(result["stats"]["stopped_early"])

    def test_run_sends_only_the_summary(self):
        cases = [case("https://example.com/SECRET.pdf", {EXPERT_A: "strong_fit"},
                      summary="A patient fell.")]
        cases[0]["nature_of_suit"] = "MARKER_NATURE"
        cases[0]["judged"]["MARKER_EXPERT"] = "strong_fit"
        client = fake_client()

        _result, error = run_ai_eval(
            self.pool, client, PROMPTS, PROFILES, cases, self.version,
            workers=1, max_cost=None,
        )

        self.assertIsNone(error)
        joined = "\n".join(client.chat.completions.calls)
        self.assertIn("A patient fell.", joined)
        for marker in ("MARKER_NATURE", "MARKER_EXPERT", "SECRET.pdf"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, joined)

    def test_log_holds_no_summary_and_no_url(self):
        cases = [case("https://example.com/SECRET_URL.pdf", {EXPERT_A: "strong_fit"},
                      summary="SECRET_SUMMARY_TEXT")]
        client = fake_client()

        with self.assertLogs(level="INFO") as logs:
            _result, error = run_ai_eval(
                self.pool, client, PROMPTS, PROFILES, cases, self.version,
                workers=1, max_cost=None,
            )

        self.assertIsNone(error)
        joined = "\n".join(logs.output)
        self.assertNotIn("SECRET_SUMMARY_TEXT", joined)
        self.assertNotIn("SECRET_URL", joined)


class TestEvaluateBoth(unittest.TestCase):

    def test_report_compares_both_on_the_same_cases(self):
        cases = [
            case("https://example.com/a.pdf", {EXPERT_B: "not_fit"},
                 summary="A dog bit a neighbour."),
            case("https://example.com/b.pdf", {EXPERT_A: "strong_fit"},
                 summary="A worker was injured when a forklift tipped over."),
        ]
        predictions = {case["url"]: [] for case in cases}

        ai_result, baseline_result = evaluate_both(cases, predictions, PROFILES)

        self.assertEqual(ai_result["cases"], len(cases))
        self.assertEqual(baseline_result["cases"], len(cases))
        self.assertEqual(baseline_result["overall"]["strong_found"]["count"], 1)


class TestWriteMisses(unittest.TestCase):

    def test_misses_file_has_the_wrong_pairs_only(self):
        url_a = "https://example.com/a.pdf"
        url_b = "https://example.com/b.pdf"
        cases = [
            case(url_a, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit", EXPERT_C: "possible_fit"},
                 summary="Summary A"),
            case(url_b, {EXPERT_A: "possible_fit"}, summary="Summary B"),
        ]
        predictions = {
            url_a: [
                {"expert": EXPERT_A, "fit": "possible_fit", "confidence": 60, "reason": "under-called"},
                {"expert": EXPERT_B, "fit": "strong_fit", "confidence": 80, "reason": "wrong match"},
                {"expert": EXPERT_C, "fit": "possible_fit", "confidence": 70, "reason": "right"},
            ],
            url_b: [],
        }

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "misses.csv")
            count, error = write_misses(path, cases, predictions)
            with open(path, encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))

        self.assertIsNone(error)
        self.assertEqual(count, 3)
        self.assertEqual(rows[0], ["case", "expert", "judged_fit", "predicted_fit", "position", "reason", "summary"])
        rows = rows[1:]
        self.assertEqual(len(rows), 3)
        case_ids = {row[0] for row in rows}
        self.assertEqual(case_ids, {
            hashlib.sha256(url_a.encode()).hexdigest()[:12],
            hashlib.sha256(url_b.encode()).hexdigest()[:12],
        })
        by_pair = {(row[1], row[2]): row for row in rows}
        self.assertEqual(by_pair[(EXPERT_A, "strong_fit")][3], "possible_fit")
        self.assertEqual(by_pair[(EXPERT_B, "not_fit")][3], "strong_fit")
        self.assertEqual(by_pair[(EXPERT_A, "possible_fit")][3], "")
        self.assertEqual(by_pair[(EXPERT_A, "strong_fit")][6], "Summary A")


if __name__ == "__main__":
    unittest.main()
