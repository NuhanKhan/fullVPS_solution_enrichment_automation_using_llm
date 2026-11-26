import os
import re
import unittest
from pathlib import Path

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.answer_key import (
    DEFAULT_SCALE,
    build_cases,
    fit_from_extract,
    load_answer_key,
    load_scales,
)
from enrichment.db import apply_schema
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 0.5  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

URL = "https://example.com/a.pdf"
OTHER_URL = "https://example.com/b.pdf"
EXPERT = "expert-a"
OTHER_EXPERT = "expert-b"
THIRD_EXPERT = "expert-c"

SUMMARY = "A patient was injured during care."
OTHER_SUMMARY = "A driver was injured in a collision."
NATURE = "medical_malpractice"

REPO_ROOT = Path(__file__).resolve().parent.parent
SCALES_PATH = REPO_ROOT / "prompts" / "fit_scales.json"
PROFILES_PATH = REPO_ROOT / DEFAULT_PROFILES_PATH

MODULE_PATH = REPO_ROOT / "enrichment" / "answer_key.py"

SCALES = {
    "expert-sedlik": {
        "field": "expert_fit",
        "strong_fit": ["high"],
        "possible_fit": ["medium"],
        "not_fit": ["not_applicable"],
    },
    "expert-morhaim": {
        "field": "morhaim_status",
        "strong_fit": ["qualified"],
        "possible_fit": ["requires_manual_review"],
        "not_fit": ["not_qualified"],
    },
    "expert-jim": {
        "field": "case_fit",
        "strong_fit": ["qualified"],
        "possible_fit": ["requires_manual_review"],
        "not_fit": ["not_qualified"],
    },
}


def extract(fit: object = "strong_fit", summary: str = SUMMARY, nature: str = NATURE,
            field: str = "expert_fit") -> dict:
    return {field: fit, "summary": summary, "nature_of_suit": nature}


def row(url: str, expert: str, extract_dict: dict) -> tuple:
    return (url, expert, extract_dict)


def save_row(pool: ConnectionPool, expert: str, url: str, extract_dict: dict) -> None:
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO extracts (expert, url, extract) VALUES (%s, %s, %s)",
            (expert, url, Jsonb(extract_dict)),
        )


class TestBuildCases(unittest.TestCase):

    def test_rows_are_grouped_by_url(self):
        cases, dropped = build_cases([row(URL, EXPERT, extract())], SCALES)

        self.assertEqual(dropped, 0)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["url"], URL)
        self.assertEqual(cases[0]["summary"], SUMMARY)
        self.assertEqual(cases[0]["nature_of_suit"], NATURE)

    def test_two_experts_on_one_url_are_both_judged(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, extract("strong_fit")),
            row(URL, OTHER_EXPERT, extract("possible_fit")),
        ], SCALES)

        self.assertEqual(dropped, 0)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["judged"], {EXPERT: "strong_fit", OTHER_EXPERT: "possible_fit"})

    def test_unknown_or_null_fit_is_not_judged(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, extract("strong_fit")),
            row(URL, OTHER_EXPERT, extract("qualified")),
            row(URL, THIRD_EXPERT, extract(None)),
        ], SCALES)

        self.assertEqual(dropped, 0)
        self.assertEqual(cases[0]["judged"], {EXPERT: "strong_fit"})

    def test_blank_summary_case_is_dropped_and_counted(self):
        cases, dropped = build_cases([
            row(URL, EXPERT, extract("strong_fit")),
            row(OTHER_URL, OTHER_EXPERT, extract("strong_fit", summary="   ")),
        ], SCALES)

        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["url"], URL)
        self.assertEqual(dropped, 1)

    def test_case_with_nothing_judged_is_dropped_and_counted(self):
        cases, dropped = build_cases([row(URL, EXPERT, extract(None))], SCALES)

        self.assertEqual(cases, [])
        self.assertEqual(dropped, 1)

    def test_cases_are_sorted_by_url(self):
        cases, dropped = build_cases([
            row(OTHER_URL, EXPERT, extract("strong_fit", summary=OTHER_SUMMARY)),
            row(URL, EXPERT, extract("strong_fit")),
        ], SCALES)

        self.assertEqual(dropped, 0)
        self.assertEqual([case["url"] for case in cases], [URL, OTHER_URL])


class TestFitScales(unittest.TestCase):

    def test_scales_map_labels(self):
        self.assertEqual(fit_from_extract({"expert_fit": "high"}, "expert-sedlik", SCALES), "strong_fit")
        self.assertEqual(fit_from_extract({"expert_fit": "medium"}, "expert-sedlik", SCALES), "possible_fit")
        self.assertEqual(fit_from_extract({"expert_fit": "not_applicable"}, "expert-sedlik", SCALES), "not_fit")
        self.assertEqual(fit_from_extract({"morhaim_status": "qualified"}, "expert-morhaim", SCALES), "strong_fit")
        self.assertEqual(
            fit_from_extract({"morhaim_status": "requires_manual_review"}, "expert-morhaim", SCALES),
            "possible_fit",
        )
        self.assertEqual(fit_from_extract({"morhaim_status": "not_qualified"}, "expert-morhaim", SCALES), "not_fit")

    def test_label_outside_the_scale_is_unknown(self):
        self.assertIsNone(fit_from_extract({"expert_fit": "low"}, "expert-sedlik", SCALES))
        self.assertIsNone(fit_from_extract({"expert_fit": "requires_manual_review"}, "expert-other", SCALES))

    def test_expert_with_its_own_field_is_read_from_it(self):
        extract_dict = {"expert_fit": "not_fit", "case_fit": "qualified"}

        self.assertEqual(fit_from_extract(extract_dict, "expert-jim", SCALES), "strong_fit")

    def test_scales_file_names_only_known_experts(self):
        profiles, profile_error = load_profiles(PROFILES_PATH)
        scales, scale_error = load_scales(SCALES_PATH)

        self.assertIsNone(profile_error)
        self.assertIsNone(scale_error)
        self.assertEqual(set(scales) - set(profiles), set())

    def test_default_scale_is_unchanged(self):
        self.assertEqual(DEFAULT_SCALE["field"], "expert_fit")
        self.assertEqual(fit_from_extract({"expert_fit": "strong_fit"}, "expert-other", SCALES), "strong_fit")
        self.assertEqual(fit_from_extract({"expert_fit": "possible_fit"}, "expert-other", SCALES), "possible_fit")
        self.assertEqual(fit_from_extract({"expert_fit": "not_fit"}, "expert-other", SCALES), "not_fit")
        self.assertIsNone(fit_from_extract({"expert_fit": "qualified"}, "expert-other", SCALES))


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

    def test_loading_reads_an_experts_own_field(self):
        save_row(self.pool, "jim_wheeler_obgyn", URL, {"case_fit": "qualified", "expert_fit": "not_fit",
                                                       "summary": SUMMARY})

        cases, error = load_answer_key(self.pool)

        self.assertIsNone(error)
        self.assertEqual(cases[0]["judged"], {"jim_wheeler_obgyn": "strong_fit"})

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
