import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import ESTIMATED_COST_PER_READING
from enrichment.db import apply_schema
from enrichment.reader import reader_version
from enrichment.reader_run import (
    dry_run_summary,
    format_run_report,
    pick_cases,
    run_read,
    run_reads,
)
from enrichment.store import load_reading, save_reading

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, readings, tool_costs, match_checks, matches, job_steps, jobs, runs, "
    "ocr_texts, extracts CASCADE"
)

URL_A = "https://example.com/a.pdf"
URL_B = "https://example.com/b.pdf"
URL_C = "https://example.com/c.pdf"
VERSION = "reader-1"

READING = {
    "summary": "A patient was sent home from an emergency department and died the next day. " * 4,
    "attorneys": [],
}

TEXT = {"text": "COMPLAINT TEXT", "source": "native", "error": None, "cost": 0.0}


def case(url: str) -> dict:
    return {"url": url, "summary": "summary", "judged": {"expert-a": "strong_fit"}}


def stored_entry(url: str) -> dict:
    return {
        "url": url,
        "version": VERSION,
        "reading": READING,
        "cost": 0.003,
        "provider": "CoreWeave",
        "tokens_in": 11000,
        "tokens_out": 900,
        "tokens_reasoning": 120,
        "seconds": 4.0,
        "source": "native",
    }


class TestPickCases(unittest.TestCase):

    def test_only_free_texts_are_read(self):
        cases = [case(URL_A), case(URL_B), case(URL_C)]

        picked = pick_cases(cases, {URL_A, URL_B}, {URL_A, URL_C}, seed=1, limit=None)

        self.assertEqual([entry["url"] for entry in picked], [URL_A])

    def test_smaller_limit_is_a_part_of_a_larger_one(self):
        cases = [case(f"https://example.com/{index}.pdf") for index in range(10)]
        answered = {entry["url"] for entry in cases}
        usable = set(answered)

        small = pick_cases(cases, answered, usable, seed=1, limit=3)
        large = pick_cases(cases, answered, usable, seed=1, limit=7)

        self.assertEqual([entry["url"] for entry in large[:3]],
                         [entry["url"] for entry in small])
        self.assertEqual(len(small), 3)
        self.assertEqual(len(large), 7)

    def test_order_comes_from_the_seed_and_the_url(self):
        cases = [case(f"https://example.com/{index}.pdf") for index in range(5)]
        answered = {entry["url"] for entry in cases}

        first = pick_cases(cases, answered, answered, seed=1, limit=None)
        second = pick_cases(list(reversed(cases)), answered, answered, seed=1, limit=None)

        self.assertEqual([entry["url"] for entry in first], [entry["url"] for entry in second])

    def test_different_seeds_give_a_different_order(self):
        cases = [case(f"https://example.com/{index}.pdf") for index in range(5)]
        answered = {entry["url"] for entry in cases}

        first = pick_cases(cases, answered, answered, seed=1, limit=None)
        second = pick_cases(cases, answered, answered, seed=2, limit=None)

        self.assertNotEqual([entry["url"] for entry in first],
                            [entry["url"] for entry in second])

    def test_limit_stops_the_list(self):
        cases = [case(f"https://example.com/{index}.pdf") for index in range(10)]
        answered = {entry["url"] for entry in cases}

        picked = pick_cases(cases, answered, answered, seed=1, limit=2)

        self.assertEqual(len(picked), 2)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunReads(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])
        self.asked = []

    def get_text(self, pool, mistral, row_index, url, steps=None, month=None):
        self.asked.append(("text", url))
        return dict(TEXT)

    def read_case(self, client, template, text):
        self.asked.append(("read", text))
        return dict(READING), 0.003, {"provider": "CoreWeave", "tokens_in": 11000,
                                      "tokens_out": 900, "tokens_reasoning": 120}, None

    def run_reads(self, cases, read_case=None, get_text=None, max_cost=1.0):
        reader = self.read_case if read_case is None else read_case
        text = self.get_text if get_text is None else get_text
        with patch("enrichment.reader_run.get_text", text), \
                patch("enrichment.reader_run.read_case", reader):
            return run_reads(self.pool, "mistral", "openrouter", "template", VERSION, cases,
                             workers=1, max_cost=max_cost)

    def rows(self, sql: str) -> list:
        with self.pool.connection() as conn:
            return conn.execute(sql).fetchall()

    def test_limit_stops(self):
        cases = [case(f"https://example.com/{number}.pdf") for number in range(6)]

        stats, error = self.run_reads(cases, max_cost=0.005)  # 0.003 each

        self.assertIsNone(error)
        self.assertEqual(stats["asked"], 2)
        self.assertTrue(stats["stopped_early"])

    def test_failed_calls_count_towards_the_limit(self):
        cases = [case(f"https://example.com/{number}.pdf") for number in range(6)]
        calls = []

        def failed(client, template, text):
            calls.append(text)
            return None, 0.004, {"provider": "CoreWeave"}, "llm: empty reply"

        stats, error = self.run_reads(cases, read_case=failed, max_cost=0.005)

        self.assertIsNone(error)
        self.assertEqual(len(calls), 2)
        self.assertTrue(stats["stopped_early"])

    def test_text_clients_and_source_reach_the_right_place(self):
        seen = []

        def text(pool, mistral, row_index, url, steps=None, month=None):
            seen.append(("mistral", mistral))
            return {"text": f"text of {url}", "source": "ocr", "error": None, "cost": 0.0}

        def read(client, template, given):
            seen.append((client, template, given))
            return dict(READING), 0.003, {"provider": "CoreWeave"}, None

        self.run_reads([case(URL_A)], read_case=read, get_text=text)

        self.assertEqual(seen, [("mistral", "mistral"), ("openrouter", "template", f"text of {URL_A}")])
        self.assertEqual(self.rows("SELECT source FROM readings"), [("ocr",)])

    def test_stored_reading_is_not_paid_again(self):
        save_reading(self.pool, stored_entry(URL_A))

        def never(*args):
            raise AssertionError("a stored reading must not be paid for again")

        stats, error = self.run_reads([case(URL_A)], read_case=never)

        self.assertIsNone(error)
        self.assertEqual(stats["stored"], 1)
        self.assertEqual(stats["asked"], 0)
        self.assertEqual(stats["cost"], 0)

    def test_failed_reading_is_not_stored_but_its_cost_is_recorded(self):
        def failed(client, template, text):
            return None, 0.004, {"provider": "CoreWeave"}, "reader: summary is missing or too short"

        stats, error = self.run_reads([case(URL_A)], read_case=failed)

        self.assertIsNone(error)
        self.assertEqual(stats["failures"], 1)
        entry, load_error = load_reading(self.pool, URL_A, VERSION)
        self.assertIsNone(load_error)
        self.assertIsNone(entry)
        self.assertEqual(self.rows("SELECT tool, cost::float, ok FROM tool_costs"),
                         [("reader", 0.004, False)])

    def test_second_run_continues(self):
        cases = [case(URL_A), case(URL_B)]

        first, error = self.run_reads(cases)
        self.assertIsNone(error)
        self.asked.clear()
        second, error = self.run_reads(cases)

        self.assertIsNone(error)
        self.assertEqual(first["asked"], 2)
        self.assertEqual(second["asked"], 0)
        self.assertEqual(second["stored"], 2)
        self.assertEqual(len(self.rows("SELECT url FROM readings")), 2)

    def test_unreadable_pdf_is_a_failure_by_kind(self):
        def unreadable(pool, mistral, row_index, url, steps=None, month=None):
            return {"text": "", "source": None, "error": f"download: 404 not found for {url}",
                    "cost": 0.0}

        stats, error = self.run_reads([case(URL_A)], get_text=unreadable)

        self.assertIsNone(error)
        self.assertEqual(stats["failures"], 1)
        self.assertEqual(stats["asked"], 0)
        self.assertTrue(stats["errors"][0].startswith("download:"))

    def test_dry_run_summary_holds_counts_and_the_estimate(self):
        save_reading(self.pool, stored_entry(URL_A))

        summary, error = dry_run_summary(self.pool, [case(URL_A), case(URL_B)], VERSION)

        self.assertIsNone(error)
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["stored"], 1)
        self.assertEqual(summary["to_ask"], 1)
        self.assertAlmostEqual(summary["estimate"], ESTIMATED_COST_PER_READING)


class TestRunReadPassesItsSettings(unittest.TestCase):

    def run_read(self, **changes):
        args = SimpleNamespace(per_expert=3, seed=7, limit=9, max_cost=1.5,
                               workers=2, dry_run=False, **changes)
        stats = {"cases": 1, "asked": 0, "stored": 1, "failures": 0, "cost": 0.0,
                 "stopped_early": False, "errors": []}
        with patch("enrichment.reader_run.check_month",
                   return_value=({"spent": 0.0, "alert": 1.0, "stop": 2.0}, None)), \
                patch("enrichment.reader_run.load_reader_prompt", return_value=("template", None)), \
                patch("enrichment.reader_run.load_jev_question", return_value=({}, None)), \
                patch("enrichment.reader_run.load_answer_key", return_value=(["case"], None)), \
                patch("enrichment.reader_run.sample_cases",
                      return_value=(["sampled"], {})) as sample, \
                patch("enrichment.reader_run.jev_version", return_value="jev-version"), \
                patch("enrichment.reader_run.load_jev_entries",
                      return_value=({"u": {}}, None)) as entries, \
                patch("enrichment.reader_run.load_usable_urls", return_value=({"u"}, None)), \
                patch("enrichment.reader_run.pick_cases", return_value=["picked"]) as pick, \
                patch("enrichment.reader_run.run_reads", return_value=(stats, None)) as reads:
            status = run_read(None, None, None, {}, args)
        self.assertEqual(status, 0)
        return {"sample": sample, "entries": entries, "pick": pick, "reads": reads}

    def test_the_sample_settings_and_the_cost_limit_are_passed_on(self):
        calls = self.run_read()

        self.assertEqual(calls["sample"].call_args.args, (["case"], 3, 7))
        self.assertEqual(calls["entries"].call_args.args[1:], (["sampled"], "jev-version"))
        self.assertEqual(calls["pick"].call_args.args, (["sampled"], {"u"}, {"u"}, 7, 9))
        self.assertEqual(calls["reads"].call_args.args,
                         (None, None, None, "template", reader_version("template"), ["picked"],
                          2, 1.5))


class TestRunReport(unittest.TestCase):

    def test_log_holds_no_text(self):
        stats = {
            "cases": 2,
            "asked": 1,
            "stored": 1,
            "failures": 1,
            "cost": 0.003,
            "stopped_early": False,
            "errors": [f"download: 404 not found for {URL_A}", "reader: summary is missing or too short"],
        }

        report = format_run_report(stats)

        self.assertNotIn("http", report)
        self.assertNotIn("example.com", report)
        self.assertIn("1 x download: 404 not found for <link>", report)
        self.assertIn("1 x reader: summary is missing or too short", report)


if __name__ == "__main__":
    unittest.main()
