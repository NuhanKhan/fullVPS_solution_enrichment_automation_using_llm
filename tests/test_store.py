import json
import os
import tempfile
import unittest

from psycopg_pool import ConnectionPool

from enrichment.cache_import import import_cache
from enrichment.db import apply_schema
from enrichment.store import (
    load_extract,
    load_extracts_of_url,
    load_extracts_of_urls,
    load_matches_of_urls,
    load_ocr_text,
    load_readings_of_urls,
    peek_extract,
    save_extract,
    save_match,
    save_ocr_text,
    save_reading,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, reading_lookups, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

URL = "https://example.com/a.pdf"
OTHER_URL = "https://example.com/b.pdf"
EXPERT = "expert-a"
OTHER_EXPERT = "expert-b"

FAKE_EXTRACT = {"attorneys": [], "expert_fit": "not_fit"}
OTHER_FAKE_EXTRACT = {"attorneys": [], "expert_fit": "possible_fit"}


def extract_entry(**overrides) -> dict:
    entry = {
        "url": URL,
        "expert": EXPERT,
        "prompt_version": "abc123",
        "source": "native",
        "cost": 0.25,
        "email_lookup": True,
        "extract": FAKE_EXTRACT,
    }
    entry.update(overrides)
    return entry


def row_count(pool: ConnectionPool, table: str) -> int:
    with pool.connection() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def write_json(folder: str, name: str, data) -> None:
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        json.dump(data, f)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestStore(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_missing_extract_is_a_miss_not_an_error(self):
        entry, error = load_extract(self.pool, EXPERT, URL)

        self.assertIsNone(entry)
        self.assertIsNone(error)

    def test_saved_extract_loads_back_with_the_same_extract_json(self):
        saved, error = save_extract(self.pool, extract_entry())
        self.assertIsNone(error)
        self.assertTrue(saved)

        entry, error = load_extract(self.pool, EXPERT, URL)

        self.assertIsNone(error)
        self.assertEqual(entry["extract"], FAKE_EXTRACT)
        self.assertEqual(entry["url"], URL)
        self.assertEqual(entry["expert"], EXPERT)
        self.assertEqual(entry["prompt_version"], "abc123")
        self.assertEqual(entry["source"], "native")
        self.assertAlmostEqual(entry["cost"], 0.25)
        self.assertTrue(entry["email_lookup"])

    def test_saving_again_replaces_the_entry(self):
        save_extract(self.pool, extract_entry())
        save_extract(self.pool, extract_entry(extract=OTHER_FAKE_EXTRACT, cost=0.5))

        entry, error = load_extract(self.pool, EXPERT, URL)

        self.assertIsNone(error)
        self.assertEqual(entry["extract"], OTHER_FAKE_EXTRACT)
        self.assertAlmostEqual(entry["cost"], 0.5)
        self.assertEqual(row_count(self.pool, "extracts"), 1)

    def test_load_extract_updates_used_at(self):
        save_extract(self.pool, extract_entry())
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE extracts SET used_at = now() - interval '10 days' WHERE expert = %s AND url = %s",
                (EXPERT, URL),
            )
            before = conn.execute(
                "SELECT used_at FROM extracts WHERE expert = %s AND url = %s", (EXPERT, URL)
            ).fetchone()[0]

        load_extract(self.pool, EXPERT, URL)

        with self.pool.connection() as conn:
            after = conn.execute(
                "SELECT used_at FROM extracts WHERE expert = %s AND url = %s", (EXPERT, URL)
            ).fetchone()[0]
        self.assertGreater(after, before)

    def test_peek_extract_reads_without_touching_used_at(self):
        save_extract(self.pool, extract_entry())
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE extracts SET used_at = now() - interval '10 days' WHERE expert = %s AND url = %s",
                (EXPERT, URL),
            )
            before = conn.execute(
                "SELECT used_at FROM extracts WHERE expert = %s AND url = %s", (EXPERT, URL)
            ).fetchone()[0]

        entry, error = peek_extract(self.pool, EXPERT, URL)

        self.assertIsNone(error)
        self.assertEqual(entry["extract"], FAKE_EXTRACT)
        with self.pool.connection() as conn:
            after = conn.execute(
                "SELECT used_at FROM extracts WHERE expert = %s AND url = %s", (EXPERT, URL)
            ).fetchone()[0]
        self.assertEqual(after, before)

    def test_peek_extract_misses_cleanly(self):
        entry, error = peek_extract(self.pool, EXPERT, URL)

        self.assertIsNone(entry)
        self.assertIsNone(error)

    def test_same_url_for_two_experts_is_two_entries(self):
        save_extract(self.pool, extract_entry(expert=EXPERT, extract=FAKE_EXTRACT))
        save_extract(self.pool, extract_entry(expert=OTHER_EXPERT, extract=OTHER_FAKE_EXTRACT))

        first, error = load_extract(self.pool, EXPERT, URL)
        self.assertIsNone(error)
        second, error = load_extract(self.pool, OTHER_EXPERT, URL)

        self.assertIsNone(error)
        self.assertEqual(first["extract"], FAKE_EXTRACT)
        self.assertEqual(second["extract"], OTHER_FAKE_EXTRACT)
        self.assertEqual(row_count(self.pool, "extracts"), 2)

    def test_ocr_text_round_trip(self):
        saved, error = save_ocr_text(self.pool, URL, "page one text", 0.12)
        self.assertIsNone(error)
        self.assertTrue(saved)

        entry, error = load_ocr_text(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(entry["url"], URL)
        self.assertEqual(entry["text"], "page one text")
        self.assertAlmostEqual(entry["cost"], 0.12)

    def test_import_twice_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as cache_dir:
            ocr_dir = os.path.join(cache_dir, "ocr")
            os.makedirs(ocr_dir)
            write_json(cache_dir, "one.json", extract_entry())
            write_json(cache_dir, "two.json", extract_entry(url=OTHER_URL, expert=OTHER_EXPERT))
            write_json(ocr_dir, "three.json", {"url": URL, "cost": 0.12, "text": "page one text"})

            first, error = import_cache(self.pool, cache_dir)
            self.assertIsNone(error)
            second, error = import_cache(self.pool, cache_dir)

        self.assertIsNone(error)
        self.assertEqual(first, {"extracts": 2, "ocr_texts": 1, "skipped": 0})
        self.assertEqual(second, {"extracts": 2, "ocr_texts": 1, "skipped": 0})
        self.assertEqual(row_count(self.pool, "extracts"), 2)
        self.assertEqual(row_count(self.pool, "ocr_texts"), 1)

    def test_unreadable_json_file_is_skipped_and_counted(self):
        with tempfile.TemporaryDirectory() as cache_dir:
            write_json(cache_dir, "good.json", extract_entry())
            with open(os.path.join(cache_dir, "broken.json"), "w", encoding="utf-8") as f:
                f.write("{not json")

            counts, error = import_cache(self.pool, cache_dir)

        self.assertIsNone(error)
        self.assertEqual(counts, {"extracts": 1, "ocr_texts": 0, "skipped": 1})
        self.assertEqual(row_count(self.pool, "extracts"), 1)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestLoadExtractsOfUrl(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_every_expert_extract_of_one_url_is_returned(self):
        save_extract(self.pool, extract_entry())
        save_extract(self.pool, extract_entry(expert=OTHER_EXPERT, extract=OTHER_FAKE_EXTRACT))
        save_extract(self.pool, extract_entry(url=OTHER_URL))

        rows, error = load_extracts_of_url(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], FAKE_EXTRACT)
        self.assertEqual(rows[1], OTHER_FAKE_EXTRACT)

    def test_spaces_around_the_url_are_ignored(self):
        save_extract(self.pool, extract_entry())

        rows, error = load_extracts_of_url(self.pool, f" {URL} ")

        self.assertIsNone(error)
        self.assertEqual(rows, [FAKE_EXTRACT])

    def test_a_url_with_no_extract_gives_an_empty_list(self):
        rows, error = load_extracts_of_url(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(rows, [])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestBulkStore(unittest.TestCase):
    """The reads the match plan uses: one query for every selected link, never one per row."""

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])

    def tearDown(self):
        self.pool.close()

    def save_reading_entry(self, url: str, version: str = "reader-v1") -> None:
        saved, error = save_reading(self.pool, {
            "url": url, "version": version, "reading": {"summary": f"summary {url}"},
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def save_match_entry(self, url: str, version: str = "match-v1") -> None:
        saved, error = save_match(self.pool, {
            "url": url, "version": version, "matches": [], "dropped": {},
            "raw": {"scores": {}, "unknown": []},
        })
        self.assertIsNone(error)
        self.assertTrue(saved)

    def test_readings_of_urls_come_back_by_url_once(self):
        self.save_reading_entry(URL)
        self.save_reading_entry(OTHER_URL)

        found, error = load_readings_of_urls(self.pool, [URL, OTHER_URL, "https://example.com/c.pdf"],
                                             "reader-v1")

        self.assertIsNone(error)
        self.assertEqual(set(found), {URL, OTHER_URL})
        self.assertEqual(found[URL]["reading"], {"summary": f"summary {URL}"})

    def test_reading_of_another_version_is_left_out(self):
        self.save_reading_entry(URL, version="reader-v1")

        found, error = load_readings_of_urls(self.pool, [URL], "reader-v2")

        self.assertIsNone(error)
        self.assertEqual(found, {})

    def test_matches_of_urls_come_back_by_url(self):
        self.save_match_entry(URL)

        found, error = load_matches_of_urls(self.pool, [URL, OTHER_URL], "match-v1")

        self.assertIsNone(error)
        self.assertEqual(set(found), {URL})
        self.assertEqual(found[URL]["raw"], {"scores": {}, "unknown": []})

    def test_extracts_of_urls_hold_every_expert_of_the_link(self):
        self.assertIsNone(save_extract(self.pool, extract_entry())[1])
        self.assertIsNone(save_extract(self.pool, extract_entry(expert=OTHER_EXPERT))[1])
        self.assertIsNone(save_extract(self.pool, extract_entry(url=OTHER_URL))[1])

        found, error = load_extracts_of_urls(self.pool, [URL])

        self.assertIsNone(error)
        self.assertEqual(set(found), {URL})
        self.assertEqual({entry["expert"] for entry in found[URL]}, {EXPERT, OTHER_EXPERT})

    def test_spaces_around_the_links_are_ignored(self):
        save_extract(self.pool, extract_entry())

        rows, error = load_extracts_of_urls(self.pool, [f" {URL} "])

        self.assertIsNone(error)
        self.assertEqual(list(rows), [URL])

    def test_links_without_entries_are_a_miss_not_an_error(self):
        found, error = load_readings_of_urls(self.pool, [URL], "reader-v1")
        matches, match_error = load_matches_of_urls(self.pool, [URL], "match-v1")
        extracts, extract_error = load_extracts_of_urls(self.pool, [URL])

        self.assertEqual((found, error), ({}, None))
        self.assertEqual((matches, match_error), ({}, None))
        self.assertEqual((extracts, extract_error), ({}, None))

    def test_an_empty_selection_asks_the_database_nothing_wrong(self):
        found, error = load_extracts_of_urls(self.pool, [])

        self.assertEqual((found, error), ({}, None))
