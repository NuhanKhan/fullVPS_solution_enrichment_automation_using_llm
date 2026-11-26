import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import COMPLAINT_LINK_COLUMN
from enrichment.db import apply_schema
from enrichment.match_check_run import run_check_unjudged
from enrichment.store import load_check_pairs, save_extract, save_match, save_ocr_text

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, match_checks, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

JUDGE = "expert-judge"      # judged every case, so every case is in the sample
STRONG = "expert-strong"
POSSIBLE = "expert-possible"
BELOW = "expert-below"
NO_LABEL = "expert-no-label"
PROFILES = {key: {} for key in (JUDGE, STRONG, POSSIBLE, BELOW, NO_LABEL)}

NATIVE = "https://example.com/native.pdf"
SCAN_STORED = "https://example.com/scan-stored.pdf"
SCAN_LOST = "https://example.com/scan-lost.pdf"

SCORES = {
    JUDGE: [0.0, 0.1, 0.9],
    STRONG: [0.1, 0.2, 0.7],
    POSSIBLE: [0.4, 0.5, 0.1],
    BELOW: [0.8, 0.1, 0.1],
    NO_LABEL: [0.0, 0.1, 0.9],
}


def arguments(**changes) -> SimpleNamespace:
    values = {"per_expert": 10, "seed": 1, "check_seed": 1, "strong": 60, "possible": 30, "below": 20,
              "per_expert_pairs": 4, "max_cost": 1.0, "workers": 1, "dry_run": False, **changes}
    return SimpleNamespace(**values)


def fake_prompts(expert: str) -> tuple[dict, None]:
    return {"fit_field": None if expert == NO_LABEL else "expert_fit", "expert_version": "v1", "key": expert}, None


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestWholeCheck(unittest.TestCase):
    """The whole command on the test database; only the prompts, Jev's version and the paid row are stand-ins."""

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=2, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)
        for url, source in ((NATIVE, "native"), (SCAN_STORED, "ocr"), (SCAN_LOST, "ocr")):
            self.save_answer(url, JUDGE, "strong_fit", source)
            save_match(self.pool, {"url": url, "version": "jev-1", "matches": [], "dropped": {},
                                   "raw": {"scores": SCORES, "unknown": []}})
        save_ocr_text(self.pool, SCAN_STORED, "text", 0.0)

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for target, value in (
            ("load_jev_question", lambda: ({}, None)),
            ("jev_version", lambda *args: "jev-1"),
            ("load_prompts", fake_prompts),
            ("process_row", self.fake_row),
            ("MATCH_CHECK_WRONG_PATH", os.path.join(folder.name, "wrong.csv")),
        ):
            patcher = patch(f"enrichment.match_check_run.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.asked = []
        self.row_error = ""

    def save_answer(self, url: str, expert: str, fit: str | None, source: str = "native") -> None:
        saved, error = save_extract(self.pool, {
            "url": url, "expert": expert, "prompt_version": "v1", "source": source, "cost": 0.0,
            "email_lookup": False, "extract": {"attorneys": [], "expert_fit": fit, "summary": "SECRET SUMMARY"},
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def fake_row(self, pool, mistral, openrouter, prompts, expert, row, lookup_enabled, redo_changed):
        self.asked.append((row[COMPLAINT_LINK_COLUMN], expert))
        if self.row_error:
            return [{"extract_error": self.row_error, "download_error": ""}], 0.004
        self.save_answer(row[COMPLAINT_LINK_COLUMN], expert, "not_fit")
        return [{"extract_error": "", "download_error": ""}], 0.004

    def run_check(self, **changes) -> str:
        with self.assertLogs(level="INFO") as captured:
            status = run_check_unjudged(self.pool, "mistral", "openrouter", PROFILES, arguments(**changes))
        self.assertEqual(status, 0)
        return "\n".join(captured.output)

    def stored_bands(self) -> set:
        pairs, error = load_check_pairs(self.pool, "jev-1", 1)
        self.assertIsNone(error)
        return {(pair["url"], pair["expert"], pair["band"]) for pair in pairs}

    def test_the_right_pairs_are_stored_and_asked(self):
        self.run_check()

        expected = {(url, expert, band) for url in (NATIVE, SCAN_STORED)
                    for expert, band in ((STRONG, "strong"), (POSSIBLE, "possible"), (BELOW, "below"))}
        self.assertEqual(self.stored_bands(), expected)
        self.assertEqual(set(self.asked), {(url, expert) for url, expert, _ in expected})
        self.assertEqual(len(self.asked), 6)

    def test_second_run_asks_the_same_pairs_though_the_key_grew(self):
        self.run_check()
        first = sorted(self.asked)
        stored = self.stored_bands()
        self.asked.clear()

        # Every chosen pair is judged by now, so choosing again would give nothing
        output = self.run_check()

        self.assertEqual(self.stored_bands(), stored)
        self.assertEqual(sorted(self.asked), first)
        self.assertIn("6 stored pairs reused", output)

    def test_every_paid_row_is_recorded(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM tool_costs")

        self.run_check()

        with self.pool.connection() as conn:
            rows = conn.execute("SELECT tool, cost::float, ok FROM tool_costs").fetchall()
        self.assertEqual(rows, [("match check", 0.004, True)] * 6)

    def test_dry_run_counts_answered_pairs_and_the_estimate(self):
        self.run_check()
        self.asked.clear()
        # An answer without its fit label is asked again, so it is not an answered pair
        self.save_answer(NATIVE, STRONG, None)

        output = self.run_check(dry_run=True)

        self.assertIn("6 pairs, 5 already answered, 1 to ask, estimate $0.0035", output)
        self.assertEqual(self.asked, [])

    def test_thresholds_and_the_lower_limit_come_from_the_settings(self):
        with patch("enrichment.match_check_run.JEV_STRONG_THRESHOLD", 0.8), \
                patch("enrichment.match_check_run.JEV_FIT_THRESHOLD", 0.65), \
                patch("enrichment.match_check_run.MATCH_CHECK_BELOW_MIN", 0.3):
            self.run_check()

        self.assertEqual({(expert, band) for _, expert, band in self.stored_bands()},
                         {(STRONG, "possible"), (POSSIBLE, "below")})

    def test_failures_are_logged_by_kind_without_links_or_summaries(self):
        self.row_error = "llm: model returned an empty reply (finish reason: stop) for " + NATIVE

        output = self.run_check()

        self.assertIn("6 x llm: model returned an empty reply", output)
        self.assertNotIn("http", output)
        self.assertNotIn("SECRET", output)
