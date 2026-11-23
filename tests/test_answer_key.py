import os
import re
import unittest
from pathlib import Path

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.answer_key import build_cases, load_answer_key
from enrichment.db import apply_schema

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 0.5  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS job_steps, jobs, runs, ocr_texts, extracts CASCADE"

URL = "https://example.com/a.pdf"
OTHER_URL = "https://example.com/b.pdf"
EXPERT = "expert-a"
OTHER_EXPERT = "expert-b"
THIRD_EXPERT = "expert-c"

SUMMARY = "A patient was injured during care."
OTHER_SUMMARY = "A driver was injured in a collision."
NATURE = "medical_malpractice"

MODULE_PATH = Path(__file__).resolve().parent.parent / "enrichment" / "answer_key.py"


def row(url: str, expert: str, fit, summary: str = SUMMARY, nature: str = NATURE) -> tuple:
    return (url, expert, fit, summary, nature)


def save_row(pool: ConnectionPool, expert: str, url: str, extract: dict) -> None:
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO extracts (expert, url, extract) VALUES (%s, %s, %s)",
            (expert, url, Jsonb(extract)),
        )


class TestBuildCases(unittest.TestCase):

    def test_rows_are_grouped_by_url(self):
        cases, dropped = build_cases([row(URL, EXPERT, "strong_fit")])

        self.assertEqual(dropped, 0)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["url"], URL)
        self.assertEqual(cases[0]["summary"], SUMMARY)
        self.assertEqual(cases[0]["nature_of_suit"], NATURE)

    def test_two_experts_on_one_url_are_both_judged(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, "strong_fit"),
            row(URL, OTHER_EXPERT, "possible_fit"),
        ])

        self.assertEqual(dropped, 0)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["judged"], {EXPERT: "strong_fit", OTHER_EXPERT: "possible_fit"})

    def test_unknown_or_null_fit_is_not_judged(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, "strong_fit"),
            row(URL, OTHER_EXPERT, "qualified"),
            row(URL, THIRD_EXPERT, None),
        ])

        self.assertEqual(dropped, 0)
        self.assertEqual(cases[0]["judged"], {EXPERT: "strong_fit"})

    def test_blank_summary_case_is_dropped_and_counted(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, "strong_fit"),
            row(OTHER_URL, OTHER_EXPERT, "strong_fit", summary="   "),
        ])

        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["url"], URL)
        self.assertEqual(dropped, 1)

    def test_case_with_nothing_judged_is_dropped_and_counted(self):
        cases, dropped = build_cases([row(URL, EXPERT, None)])

        self.assertEqual(cases, [])
        self.assertEqual(dropped, 1)

    def test_cases_are_sorted_by_url(self):
        cases, dropped = build_cases([
            row(OTHER_URL, EXPERT, "strong_fit", summary=OTHER_SUMMARY),
            row(URL, EXPERT, "strong_fit"),
        ])

        self.assertEqual(dropped, 0)
        self.assertEqual([case["url"] for case in cases], [URL, OTHER_URL])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestLoadAnswerKey(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_loading_reads_the_test_database(self):
        save_row(self.pool, EXPERT, URL, {"expert_fit": "strong_fit", "summary": SUMMARY, "nature_of_suit": NATURE})
        save_row(self.pool, OTHER_EXPERT, URL, {"expert_fit": "possible_fit", "summary": SUMMARY})
        save_row(self.pool, EXPERT, OTHER_URL, {"expert_fit": "not_fit", "summary": OTHER_SUMMARY})

        cases, error = load_answer_key(self.pool)

        self.assertIsNone(error)
        by_url = {case["url"]: case for case in cases}
        self.assertEqual(set(by_url), {URL, OTHER_URL})
        self.assertEqual(by_url[URL]["judged"], {EXPERT: "strong_fit", OTHER_EXPERT: "possible_fit"})
        self.assertEqual(by_url[OTHER_URL]["judged"], {EXPERT: "not_fit"})

    def test_database_error_is_returned_not_raised(self):
        bad_pool = ConnectionPool(BAD_DB_URL, min_size=0, max_size=1, timeout=BAD_DB_TIMEOUT, open=False)
        bad_pool.open()
        try:
            cases, error = load_answer_key(bad_pool)
        finally:
            bad_pool.close()

        self.assertIsNone(cases)
        self.assertTrue(error.startswith("db: "))


class TestNoWrites(unittest.TestCase):

    def test_module_has_no_write_statements(self):
        source = MODULE_PATH.read_text(encoding="utf-8").upper()

        for statement in ("INSERT", "UPDATE", "DELETE"):
            with self.subTest(statement=statement):
                self.assertIsNone(re.search(rf"\b{statement}\b", source))


if __name__ == "__main__":
    unittest.main()
