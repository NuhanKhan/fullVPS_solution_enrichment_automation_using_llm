import os
import unittest

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.store import load_match, save_match

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 0.5  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

URL = "https://example.com/a.pdf"
VERSION = "abc123def456"

MATCHES = [
    {"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "It fits."},
]
DROPPED = {"unknown_expert": 1, "bad_fit": 0, "repeated": 2}
RAW = {
    "scores": {"expert-a": [0.1, 0.2, 0.7], "expert-c": [0.2, 0.3, 0.5]},
    "unknown": ["expert-b"],
}


def match_entry(**overrides) -> dict:
    entry = {
        "url": URL,
        "version": VERSION,
        "matches": MATCHES,
        "dropped": DROPPED,
        "cost": 0.002,
        "provider": "CoreWeave",
        "tokens_in": 100,
        "tokens_out": 50,
        "tokens_reasoning": 10,
        "seconds": 1.5,
        "raw": None,
    }
    entry.update(overrides)
    return entry


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestMatchStore(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_missing_match_is_a_miss_not_an_error(self):
        entry, error = load_match(self.pool, URL, VERSION)

        self.assertIsNone(entry)
        self.assertIsNone(error)

    def test_saved_match_loads_back_with_the_same_values(self):
        saved, error = save_match(self.pool, match_entry())
        self.assertIsNone(error)
        self.assertTrue(saved)

        entry, error = load_match(self.pool, URL, VERSION)

        self.assertIsNone(error)
        self.assertEqual(entry["url"], URL)
        self.assertEqual(entry["version"], VERSION)
        self.assertEqual(entry["matches"], MATCHES)
        self.assertEqual(entry["dropped"], DROPPED)
        self.assertAlmostEqual(entry["cost"], 0.002)
        self.assertEqual(entry["provider"], "CoreWeave")
        self.assertEqual(entry["tokens_in"], 100)
        self.assertEqual(entry["tokens_out"], 50)
        self.assertEqual(entry["tokens_reasoning"], 10)
        self.assertAlmostEqual(entry["seconds"], 1.5)
        self.assertIsNone(entry["raw"])

    def test_raw_is_stored_and_loaded(self):
        save_match(self.pool, match_entry(raw=RAW))

        entry, error = load_match(self.pool, URL, VERSION)

        self.assertIsNone(error)
        self.assertEqual(entry["raw"], RAW)

    def test_schema_can_be_applied_to_the_old_table(self):
        with self.pool.connection() as conn:
            conn.execute("DROP TABLE matches")
            conn.execute(
                "CREATE TABLE matches ("
                "url text NOT NULL, version text NOT NULL, matches jsonb, dropped jsonb, "
                "cost numeric, provider text, tokens_in int, tokens_out int, "
                "tokens_reasoning int, seconds numeric, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "PRIMARY KEY (url, version))"
            )
            conn.execute(
                "INSERT INTO matches (url, version, matches, dropped) VALUES (%s, %s, %s, %s)",
                (URL, VERSION, "[]", "{}"),
            )

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        with self.pool.connection() as conn:
            columns = [row[0] for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'matches' ORDER BY ordinal_position"
            ).fetchall()]
            row = conn.execute("SELECT url, raw FROM matches").fetchone()
        self.assertIn("raw", columns)
        self.assertEqual(row, (URL, None))

    def test_saving_again_replaces_the_entry(self):
        save_match(self.pool, match_entry())
        save_match(self.pool, match_entry(matches=[], cost=0.5))

        entry, error = load_match(self.pool, URL, VERSION)

        self.assertIsNone(error)
        self.assertEqual(entry["matches"], [])
        self.assertAlmostEqual(entry["cost"], 0.5)
        with self.pool.connection() as conn:
            count = conn.execute("SELECT count(*) FROM matches").fetchone()[0]
        self.assertEqual(count, 1)

    def test_database_error_is_returned_not_raised(self):
        bad_pool = ConnectionPool(BAD_DB_URL, min_size=0, max_size=1, timeout=BAD_DB_TIMEOUT, open=False)
        bad_pool.open()
        try:
            entry, error = load_match(bad_pool, URL, VERSION)
        finally:
            bad_pool.close()

        self.assertIsNone(entry)
        self.assertTrue(error.startswith("db: "))


if __name__ == "__main__":
    unittest.main()
