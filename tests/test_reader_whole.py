import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import JEV_MODEL
from enrichment.db import apply_schema
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.jev_match import jev_version, load_jev_question
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.reader_run import pick_cases
from enrichment.store import save_extract, save_match, save_reading
from match_tool import (
    run_ai_eval_command,
    run_compare_summaries_command,
    run_read_command,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 3

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, readings, tool_costs, match_checks, matches, job_steps, jobs, runs, "
    "ocr_texts, extracts CASCADE"
)

EXPERT = "ariel_cohen_emergency_medicine"
OTHER_EXPERT = "al_vangura_motor_vehicle"

URLS = [f"https://example.com/case-{index}.pdf" for index in range(5)]
SECRET_SUMMARY = "SECRET SUMMARY OF A COMPLAINT"

READING_SUMMARY = (
    "The plaintiff sues a hospital and a doctor over care in an emergency department. "
    "The complaint says the patient was sent home with chest pain and returned the next "
    "day in cardiac arrest. It alleges a missed heart attack and a premature discharge, "
    "and asks for damages for the death. The claims are medical negligence and wrongful "
    "death."
)

ATTORNEYS = [
    {"first_name": "Ana", "last_name": "Ruiz", "email": "ana@example-firm.test",
     "phone": None, "address": None, "firm": "Ruiz Law", "side": "plaintiff"},
]

SCORES = {
    EXPERT: [0.1, 0.2, 0.7],
    OTHER_EXPERT: [0.3, 0.5, 0.2],
}


def read_arguments(**changes) -> SimpleNamespace:
    values = {"path": DEFAULT_PROFILES_PATH, "per_expert": 10, "seed": 1, "limit": 3,
              "max_cost": 1.0, "workers": 1, "dry_run": False, **changes}
    return SimpleNamespace(**values)


def eval_arguments(**changes) -> SimpleNamespace:
    values = {"path": DEFAULT_PROFILES_PATH, "engine": "jev", "summary": "reader",
              "per_expert": 10, "seed": 1, "max_cost": 1.0, "workers": 1, "dry_run": False,
              **changes}
    return SimpleNamespace(**values)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class WholeReaderTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        self.profiles, error = load_profiles(DEFAULT_PROFILES_PATH)
        self.assertIsNone(error)
        question, error = load_jev_question()
        self.assertIsNone(error)
        self.expert_version = jev_version(self.profiles, question, JEV_MODEL)
        template, error = load_reader_prompt()
        self.assertIsNone(error)
        self.reader_version = reader_version(template)
        self.jev_reader_version = jev_version(
            self.profiles, question, JEV_MODEL, self.reader_version
        )

    def add_case(self, url: str, reading: bool = False) -> None:
        saved, error = save_extract(self.pool, {
            "url": url, "expert": EXPERT, "prompt_version": "v1", "source": "native", "cost": 0.0,
            "email_lookup": False,
            "extract": {"attorneys": ATTORNEYS, "expert_fit": "strong_fit",
                        "summary": SECRET_SUMMARY},
        })
        self.assertIsNone(error)
        self.assertTrue(saved)
        save_match(self.pool, {
            "url": url, "version": self.expert_version, "matches": [], "dropped": {},
            "cost": 0.0, "raw": {"scores": SCORES, "unknown": []},
        })
        if reading:
            saved, error = save_reading(self.pool, {
                "url": url, "version": self.reader_version,
                "reading": {"summary": READING_SUMMARY, "attorneys": ATTORNEYS},
                "cost": 0.003, "provider": "CoreWeave", "tokens_in": 11000, "tokens_out": 900,
                "tokens_reasoning": 120, "seconds": 4.0, "source": "native",
            })
            self.assertIsNone(error)
            self.assertTrue(saved)

    def rows(self, sql: str, params: tuple = ()) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def command_pool(self) -> SimpleNamespace:
        """The test pool behind the command's own get_db_pool, so nothing touches the real database."""

        return SimpleNamespace(connection=self.pool.connection, close=lambda: None)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestWholeRead(WholeReaderTestCase):

    def setUp(self):
        super().setUp()
        for url in URLS:
            self.add_case(url)
        self.asked = []

    def fake_text(self, pool, mistral, row_index, url, steps=None, month=None):
        self.asked.append(("text", url))
        return {"text": "COMPLAINT TEXT", "source": "native", "error": None, "cost": 0.0}

    def fake_read(self, client, template, text):
        self.asked.append(("read", text))
        return ({"summary": READING_SUMMARY, "attorneys": ATTORNEYS}, 0.003,
                {"provider": "CoreWeave", "tokens_in": 11000, "tokens_out": 900,
                 "tokens_reasoning": 120}, None)

    def run_command(self, args) -> str:
        with patch("match_tool.get_db_pool", return_value=self.command_pool()), \
                patch("enrichment.reader_run.get_text", self.fake_text), \
                patch("enrichment.reader_run.read_case", self.fake_read), \
                self.assertLogs(level="INFO") as captured:
            status = run_read_command(args)
        self.assertEqual(status, 0, "\n".join(captured.output))
        return "\n".join(captured.output)

    def test_the_sample_is_read_with_the_neutral_reader(self):
        output = self.run_command(read_arguments())

        self.assertEqual(len(self.asked), 6)
        self.assertEqual(len(self.rows("SELECT url FROM readings")), 3)
        self.assertEqual(self.rows("SELECT tool, cost::float, ok FROM tool_costs"),
                         [("reader", 0.003, True)] * 3)
        self.assertIn("asked 3", output)
        self.assertIn("stored 0", output)

    def test_second_run_continues(self):
        self.run_command(read_arguments())

        output = self.run_command(read_arguments(limit=5))

        self.assertIn("asked 2", output)
        self.assertIn("stored 3", output)
        self.assertEqual(len(self.rows("SELECT url FROM readings")), 5)

    def test_dry_run_calls_and_stores_nothing(self):
        def never(*args, **kwargs):
            raise AssertionError("a dry run must not call the API or read a PDF")

        with patch("match_tool.get_db_pool", return_value=self.command_pool()), \
                patch("enrichment.reader_run.get_text", never), \
                patch("enrichment.reader_run.read_case", never), \
                self.assertLogs(level="INFO") as captured:
            status = run_read_command(read_arguments(max_cost=None, dry_run=True))

        self.assertEqual(status, 0, "\n".join(captured.output))
        self.assertIn("3 to read", "\n".join(captured.output))
        self.assertEqual(self.rows("SELECT url FROM readings"), [])

    def test_dry_run_counts_a_reading_stored_by_an_earlier_run(self):
        self.run_command(read_arguments())

        with patch("match_tool.get_db_pool", return_value=self.command_pool()), \
                self.assertLogs(level="INFO") as captured:
            status = run_read_command(read_arguments(limit=3, max_cost=None, dry_run=True))

        output = "\n".join(captured.output)
        self.assertEqual(status, 0, output)
        self.assertIn("3 already read", output)
        self.assertIn("0 to read", output)

    def test_per_expert_limits_the_sample(self):
        output = self.run_command(read_arguments(per_expert=2, limit=10))

        self.assertIn("asked 2", output)
        self.assertEqual(len(self.rows("SELECT url FROM readings")), 2)

    def test_seed_orders_the_sample(self):
        expected = pick_cases([{"url": url} for url in URLS], set(URLS), set(URLS),
                              seed=2, limit=2)

        self.run_command(read_arguments(seed=2, limit=2))

        asked_urls = [value for kind, value in self.asked if kind == "text"]
        self.assertEqual(asked_urls, [case["url"] for case in expected])

    def test_cost_limit_stops_before_the_first_read(self):
        output = self.run_command(read_arguments(max_cost=0.0))

        self.assertEqual(self.asked, [])
        self.assertIn("asked 0", output)

    def test_log_holds_no_link_and_no_summary(self):
        output = self.run_command(read_arguments())

        self.assertNotIn("http", output)
        self.assertNotIn("example.com", output)
        self.assertNotIn("SECRET", output)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestWholeAiEvalWithReader(WholeReaderTestCase):

    def setUp(self):
        super().setUp()
        for url in URLS[:2]:
            self.add_case(url, reading=True)
        self.add_case(URLS[2])

    def test_only_reading_summaries_are_sent_and_stored_apart(self):
        states = []

        def fake_ask(session, api_key, model, state, questions, *args, **kwargs):
            states.append(state)
            return ({EXPERT: {"type": "score", "probabilities": {"0": 0.1, "1": 0.2, "2": 0.7}}},
                    0.0003, {"provider": "TypeSafe"}, None)

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch("match_tool.get_db_pool", return_value=self.command_pool()), \
                patch("enrichment.jev_match.ask_decisions", fake_ask), \
                patch("enrichment.match_run.MATCH_MISSES_PATTERN",
                      os.path.join(folder.name, "misses.csv")), \
                self.assertLogs(level="INFO") as captured:
            status = run_ai_eval_command(eval_arguments())

        self.assertEqual(status, 0, "\n".join(captured.output))
        self.assertEqual(states, [{"complaint_summary": READING_SUMMARY}] * 2)
        versions = {row[0] for row in self.rows("SELECT version FROM matches")}
        self.assertIn(self.expert_version, versions)
        self.assertIn(self.jev_reader_version, versions)
        stored = self.rows(
            "SELECT url FROM matches WHERE version = %s ORDER BY url", (self.jev_reader_version,)
        )
        self.assertEqual([row[0] for row in stored], URLS[:2])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestWholeCompareSummaries(WholeReaderTestCase):

    def setUp(self):
        super().setUp()
        for url in URLS[:2]:
            self.add_case(url, reading=True)
            save_match(self.pool, {
                "url": url, "version": self.jev_reader_version, "matches": [], "dropped": {},
                "cost": 0.0, "raw": {"scores": SCORES, "unknown": []},
            })
        self.add_case(URLS[2])

    def test_compare_summaries_reports_the_cases_with_both_answers(self):
        args = SimpleNamespace(path=DEFAULT_PROFILES_PATH, per_expert=10, seed=1)

        with patch("match_tool.get_db_pool", return_value=self.command_pool()), \
                patch("enrichment.decisions.ask_decisions",
                      side_effect=AssertionError("a free command must not call the API")), \
                self.assertLogs(level="INFO") as captured:
            status = run_compare_summaries_command(args)

        output = "\n".join(captured.output)
        self.assertEqual(status, 0, output)
        self.assertIn("Expert summaries:", output)
        self.assertIn("Reader summaries:", output)
        self.assertIn("band agreement", output.lower())
        self.assertIn("attorney emails: same 2, fewer 0, more 0, one_none 0, different 0", output)
        self.assertIn("cases both summaries answered: 2", output)


if __name__ == "__main__":
    unittest.main()
