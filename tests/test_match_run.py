import csv
import hashlib
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import JEV_MODEL, MATCH_MAX_MATCHES
from enrichment.db import apply_schema
from enrichment.jev_match import JevEngine
from enrichment.match_run import evaluate_both, run_ai_eval, write_misses
from enrichment.matchmaker import DeepSeekEngine
from enrichment.store import load_match, save_match

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"

PROMPTS = {
    "system": "Experts:\n{{profiles}}\nAt most {{max_matches}}.",
    "user": "<<<SUMMARY\n{{summary}}\nSUMMARY>>>",
}

JEV_QUESTION = {
    "instructions": "Field: {{specialty}}\nAccepts: {{accepts}}\nRejects: {{rejects}}",
    "levels": ["0 not the field", "1 a smaller part", "2 central"],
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


def deepseek_engine(client) -> DeepSeekEngine:
    return DeepSeekEngine(client, PROMPTS, PROFILES)


class FakeDecisionsResponse:

    def __init__(self, payload: dict):
        self.status_code = 200
        self.payload = payload

    def json(self):
        return self.payload


class FakeDecisionsSession:

    def __init__(self, answers: dict, cost: float = 0.0006):
        self.answers = answers
        self.cost = cost
        self.calls = []

    def post(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return FakeDecisionsResponse({
            "answers": self.answers,
            "id": "answer-1",
            "model": "typesafe/jev-1.14-2026",
            "provider": "TypeSafe",
            "usage": {"cost": self.cost, "input_tokens": 476, "output_tokens": 70},
        })


def jev_answers(probabilities: dict | None = None) -> dict:
    probabilities = probabilities or {"0": 0.1, "1": 0.2, "2": 0.7}
    return {
        expert: {"type": "score", "score": 1.5, "confidence": 0.9, "probabilities": probabilities}
        for expert in (EXPERT_A, EXPERT_B, EXPERT_C)
    }


def refusal_answers() -> dict:
    return {expert: {"type": "refusal"} for expert in (EXPERT_A, EXPERT_B, EXPERT_C)}


def jev_engine(session, fit_threshold: float = 0.5,
               strong_threshold: float = 0.5) -> JevEngine:
    return JevEngine(
        session, "key", JEV_MODEL, JEV_QUESTION, PROFILES, fit_threshold,
        strong_threshold, MATCH_MAX_MATCHES,
    )


def sample(number: int = 4) -> list[dict]:
    return [
        case(f"https://example.com/{index}.pdf", {EXPERT_A: "strong_fit"}, summary=f"case-{index}")
        for index in range(number)
    ]


def run_stats() -> dict:
    return {
        "cases": 0, "asked": 0, "stored": 0, "failures": 0, "store_errors": 0,
        "cost": 0.0, "seconds": 0.0, "cost_per_case": None, "seconds_per_case": None,
        "dropped": {"unknown_expert": 0, "bad_fit": 0, "repeated": 0},
        "stopped_early": False, "errors": [], "predictions": {}, "unknown": {},
    }


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunAiEval(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)
        # A test run must never overwrite the misses file of a real test
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pattern = os.path.join(folder.name, "misses_{engine}.csv")
        self.misses_pattern = pattern
        patcher = patch("enrichment.match_run.MATCH_MISSES_PATTERN", pattern)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def run_eval(self, engine, cases, workers: int = 1, max_cost: float | None = 1.0,
                 dry_run: bool = False):
        return run_ai_eval(
            self.pool, engine, PROFILES, cases, workers=workers, max_cost=max_cost,
            dry_run=dry_run,
        )

    def test_dry_run_calls_nothing(self):
        cases = sample(2)
        engine = deepseek_engine(fake_client())
        save_match(self.pool, {
            "url": cases[0]["url"],
            "version": engine.version,
            "matches": [],
            "dropped": {"unknown_expert": 0, "bad_fit": 0, "repeated": 0},
            "cost": 0.002,
            "provider": "CoreWeave",
            "tokens_in": 1,
            "tokens_out": 1,
            "tokens_reasoning": 0,
            "seconds": 1.0,
        })

        result, error = self.run_eval(engine, cases, workers=2, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["cases"], 2)
        self.assertEqual(result["stored"], 1)
        self.assertEqual(result["to_ask"], 1)
        self.assertEqual(engine.client.chat.completions.calls, [])

    def test_dry_run_uses_the_engines_own_estimate(self):
        cases = sample(3)
        deepseek = deepseek_engine(fake_client())
        jev = jev_engine(FakeDecisionsSession(jev_answers()))

        deepseek_result, error = self.run_eval(deepseek, cases, dry_run=True)
        jev_result, error = self.run_eval(jev, cases, dry_run=True)

        self.assertIsNone(error)
        self.assertAlmostEqual(deepseek_result["estimate"], 3 * deepseek.estimated_cost)
        self.assertAlmostEqual(jev_result["estimate"], 3 * jev.estimated_cost)
        self.assertNotEqual(deepseek_result["estimate"], jev_result["estimate"])

    def test_misses_file_is_named_for_the_engine(self):
        cases = sample(1)

        self.run_eval(deepseek_engine(fake_client()), cases)
        self.run_eval(jev_engine(FakeDecisionsSession(jev_answers())), cases)

        self.assertTrue(os.path.exists(self.misses_pattern.format(engine="deepseek")))
        self.assertTrue(os.path.exists(self.misses_pattern.format(engine="jev")))

    def test_max_cost_stops_and_the_second_run_continues(self):
        cases = sample(4)
        engine = deepseek_engine(fake_client())

        first, error = self.run_eval(engine, cases, max_cost=0.003)
        self.assertIsNone(error)
        self.assertEqual(len(engine.client.chat.completions.calls), 2)
        self.assertTrue(first["stats"]["stopped_early"])

        second, error = self.run_eval(engine, cases, max_cost=1.0)
        self.assertIsNone(error)
        self.assertEqual(len(engine.client.chat.completions.calls), 4)
        self.assertEqual(len(set(engine.client.chat.completions.calls)), 4)
        self.assertFalse(second["stats"]["stopped_early"])

    def test_stored_case_is_not_asked_again(self):
        cases = sample(3)
        engine = deepseek_engine(fake_client())

        _first, error = self.run_eval(engine, cases)
        self.assertIsNone(error)
        self.assertEqual(len(engine.client.chat.completions.calls), 3)

        second, error = self.run_eval(engine, cases)
        self.assertIsNone(error)
        self.assertEqual(len(engine.client.chat.completions.calls), 3)
        self.assertEqual(second["stats"]["stored"], 3)

    def test_failed_call_is_not_stored(self):
        cases = sample(1)
        engine = deepseek_engine(fake_client('{"foo": 1}'))

        result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["failures"], 1)
        entry, error = load_match(self.pool, cases[0]["url"], engine.version)
        self.assertIsNone(error)
        self.assertIsNone(entry)

    def test_unanswered_cases_count_in_no_rate(self):
        # Two of four are asked before the limit: the other two are unknown, not missed
        cases = sample(4)
        answer = '{"matches": [{"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "x"}]}'

        result, error = self.run_eval(deepseek_engine(fake_client(answer)), cases, max_cost=0.003)

        self.assertIsNone(error)
        self.assertEqual(result["ai"]["cases"], 2)
        self.assertEqual(result["baseline"]["cases"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["count"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 2)
        self.assertEqual(result["stats"]["misses"], 0)
        self.assertIn("2 of 4 cases answered", result["report"])

    def test_failed_cases_count_in_no_rate_and_their_kind_is_reported(self):
        result, error = self.run_eval(deepseek_engine(fake_client('{"foo": 1}')), sample(2))

        self.assertIsNone(error)
        self.assertEqual(result["ai"]["cases"], 0)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 0)
        self.assertIn("2 x match: matches is missing or not a list", result["report"])

    def test_cost_per_case_counts_only_the_cases_asked_now(self):
        cases = sample(4)
        engine = deepseek_engine(fake_client())
        self.run_eval(engine, cases[:3])

        result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["asked"], 1)
        self.assertAlmostEqual(result["stats"]["cost_per_case"], 0.002)

    def test_stored_answers_are_evaluated_too(self):
        answer = '{"matches": [{"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "x"}]}'
        cases = sample(2)
        engine = deepseek_engine(fake_client(answer))
        self.run_eval(engine, cases)

        result, error = self.run_eval(deepseek_engine(fake_client("not asked")), cases)

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["stored"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["count"], 2)

    def test_failed_calls_count_towards_the_limit(self):
        engine = deepseek_engine(fake_client('{"foo": 1}'))

        result, error = self.run_eval(engine, sample(10), max_cost=0.003)

        self.assertIsNone(error)
        self.assertEqual(len(engine.client.chat.completions.calls), 2)
        self.assertTrue(result["stats"]["stopped_early"])

    def test_run_sends_only_the_summary(self):
        cases = [case("https://example.com/SECRET.pdf", {EXPERT_A: "strong_fit"},
                      summary="A patient fell.")]
        cases[0]["nature_of_suit"] = "MARKER_NATURE"
        cases[0]["judged"]["MARKER_EXPERT"] = "strong_fit"
        engine = deepseek_engine(fake_client())

        _result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        joined = "\n".join(engine.client.chat.completions.calls)
        self.assertIn("A patient fell.", joined)
        for marker in ("MARKER_NATURE", "MARKER_EXPERT", "SECRET.pdf"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, joined)

    def test_log_holds_no_summary_and_no_url(self):
        cases = [case("https://example.com/SECRET_URL.pdf", {EXPERT_A: "strong_fit"},
                      summary="SECRET_SUMMARY_TEXT")]
        engine = deepseek_engine(fake_client())

        with self.assertLogs(level="INFO") as logs:
            _result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        joined = "\n".join(logs.output)
        self.assertNotIn("SECRET_SUMMARY_TEXT", joined)
        self.assertNotIn("SECRET_URL", joined)

    def test_deepseek_answers_of_026_are_still_found(self):
        # A row stored by 026 has no raw column value and must still be used
        cases = sample(1)
        engine = deepseek_engine(fake_client())
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO matches (url, version, matches, dropped, cost, provider, "
                "tokens_in, tokens_out, tokens_reasoning, seconds) "
                "VALUES (%s, %s, %s, %s, 0.002, 'CoreWeave', 1, 1, 0, 1.0)",
                (cases[0]["url"], engine.version, "[]", "{}"),
            )

        result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        self.assertEqual(result["stats"]["stored"], 1)
        self.assertEqual(len(engine.client.chat.completions.calls), 0)

    def test_jev_answer_is_stored_with_raw_and_not_asked_again(self):
        cases = sample(2)
        session = FakeDecisionsSession(jev_answers())
        engine = jev_engine(session)

        _result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        self.assertEqual(len(session.calls), 2)
        entry, error = load_match(self.pool, cases[0]["url"], engine.version)
        self.assertIsNone(error)
        self.assertEqual(entry["raw"]["scores"][EXPERT_A], [0.1, 0.2, 0.7])
        self.assertEqual(entry["raw"]["unknown"], [])
        self.assertTrue(entry["matches"])

        second_session = FakeDecisionsSession(jev_answers())
        second, error = self.run_eval(jev_engine(second_session), cases)

        self.assertIsNone(error)
        self.assertEqual(len(second_session.calls), 0)
        self.assertEqual(second["stats"]["stored"], 2)

    def test_failed_jev_call_is_not_stored_and_counts_towards_the_limit(self):
        session = FakeDecisionsSession(refusal_answers(), cost=0.0006)
        engine = jev_engine(session)
        cases = sample(10)

        result, error = self.run_eval(engine, cases, max_cost=0.0013)

        self.assertIsNone(error)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(result["stats"]["failures"], 3)
        self.assertAlmostEqual(result["stats"]["cost"], 0.0018, places=6)
        self.assertTrue(result["stats"]["stopped_early"])
        entry, error = load_match(self.pool, cases[0]["url"], engine.version)
        self.assertIsNone(error)
        self.assertIsNone(entry)

    def test_new_thresholds_need_no_call(self):
        cases = sample(2)
        engine = jev_engine(FakeDecisionsSession(jev_answers()))
        self.run_eval(engine, cases)

        unused = FakeDecisionsSession(jev_answers())
        stricter = jev_engine(unused, fit_threshold=0.95, strong_threshold=0.95)
        result, error = self.run_eval(stricter, cases)

        self.assertIsNone(error)
        self.assertEqual(stricter.version, engine.version)
        self.assertEqual(len(unused.calls), 0)
        self.assertEqual(result["stats"]["stored"], 2)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["count"], 0)
        self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 2)

    def test_jev_log_holds_no_summary_and_no_url(self):
        cases = [case("https://example.com/SECRET_URL.pdf", {EXPERT_A: "strong_fit"},
                      summary="SECRET_SUMMARY_TEXT")]
        engine = jev_engine(FakeDecisionsSession(jev_answers()))

        with self.assertLogs(level="INFO") as logs:
            _result, error = self.run_eval(engine, cases)

        self.assertIsNone(error)
        joined = "\n".join(logs.output)
        self.assertNotIn("SECRET_SUMMARY_TEXT", joined)
        self.assertNotIn("SECRET_URL", joined)

    def recorded_costs(self) -> list:
        with self.pool.connection() as conn:
            return conn.execute("SELECT tool, cost::float, ok FROM tool_costs ORDER BY id").fetchall()

    def test_every_paid_call_is_recorded_once(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM tool_costs")
        cases = sample(2)
        for _ in range(2):  # the second time both are stored, so nothing is paid
            run_ai_eval(self.pool, jev_engine(FakeDecisionsSession(jev_answers())), PROFILES, cases, workers=1, max_cost=1.0)

        self.assertEqual(self.recorded_costs(), [("matchmaker jev", 0.0006, True)] * 2)

    def test_failed_paid_call_is_recorded_too(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM tool_costs")

        run_ai_eval(self.pool, deepseek_engine(fake_client('{"foo": 1}')), PROFILES, sample(1), workers=1, max_cost=1.0)

        self.assertEqual(self.recorded_costs(), [("matchmaker deepseek", 0.002, False)])

    def test_expert_jev_could_not_score_is_in_no_rate_fresh_or_stored(self):
        # expert-a is refused, so the judged strong fit is unknown, not missed
        answers = jev_answers()
        answers[EXPERT_A] = {"type": "refusal"}
        cases = sample(2)

        for attempt in ("fresh", "stored"):
            with self.subTest(attempt=attempt):
                result, error = run_ai_eval(
                    self.pool, jev_engine(FakeDecisionsSession(answers)), PROFILES, cases, workers=1, max_cost=1.0,
                )

                self.assertIsNone(error)
                self.assertEqual(result["ai"]["overall"]["strong_found"]["total"], 0)
                self.assertEqual(result["baseline"]["overall"]["strong_found"]["total"], 2)
                self.assertEqual(result["stats"]["misses"], 0)

    def test_engine_apart_list_is_used_in_the_evaluation(self):
        cases = sample(1)

        class ApartEngine:
            name = "apart"
            estimated_cost = 0.0
            version = "version-apart"

            def __init__(self):
                self.apart = {"expert-x": 0.5}

            def ask(self, case):
                return ([
                    {"expert": "expert-x", "fit": "strong_fit"},
                    {"expert": EXPERT_A, "fit": "strong_fit"},
                ], 0.0, {}, None)

            def predictions(self, entry, named=()):
                return entry["matches"]

            def unknown(self, entry):
                return []

        result, error = run_ai_eval(
            self.pool, ApartEngine(), PROFILES, cases, workers=1, max_cost=1.0,
        )

        self.assertIsNone(error)
        self.assertEqual(result["ai"]["overall"]["rank_first"]["count"], 1)
        self.assertEqual(result["ai"]["overall"]["rank_first"]["total"], 1)

    def test_engine_argument_is_passed_on(self):
        class RecordingEngine:
            name = "recording"
            estimated_cost = 0.01
            version = "version-recording"

            def ask(self, case):
                raise AssertionError("ask must not be called here")

            def predictions(self, entry, named=()):
                return []

            def unknown(self, entry):
                return []

        engine = RecordingEngine()
        with patch("enrichment.match_run.run_cases", return_value=(run_stats(), None)) as run_cases:
            result, error = self.run_eval(engine, sample(1))

        self.assertIsNone(error)
        self.assertIs(run_cases.call_args.args[1], engine)
        self.assertEqual(result["stats"]["cases"], 0)


class TestEvaluateBoth(unittest.TestCase):

    def test_apart_entries_count_in_no_rank_for_both_lists(self):
        url = "https://example.com/a.pdf"
        cases = [case(url, {EXPERT_A: "strong_fit"}, summary="forklift tip-over industrial equipment")]
        profiles = {
            "expert-x": profile("Forklift safety", ["forklift tip-over", "industrial equipment"]),
            EXPERT_A: profile("Forklift safety", ["forklift tip-over"]),
        }
        predictions = {
            url: [
                {"expert": "expert-x", "fit": "strong_fit", "apart": True},
                {"expert": EXPERT_A, "fit": "strong_fit"},
            ],
        }

        ai_result, baseline_result = evaluate_both(cases, predictions, profiles, apart={"expert-x": 0.5})

        self.assertEqual(ai_result["overall"]["rank_first"]["count"], 1)
        self.assertEqual(baseline_result["overall"]["rank_first"]["count"], 1)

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

    def test_expert_the_engine_could_not_score_is_no_miss(self):
        url = "https://example.com/a.pdf"
        cases = [case(url, {EXPERT_A: "strong_fit", EXPERT_B: "strong_fit"}, summary="Summary A")]

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "misses.csv")
            count, error = write_misses(path, cases, {url: []}, {url: [EXPERT_A]})
            with open(path, encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))

        self.assertIsNone(error)
        self.assertEqual(count, 1)
        self.assertEqual(rows[1][1], EXPERT_B)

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
