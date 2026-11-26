import os
import unittest

import psycopg
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.email_lookup import name_key
from enrichment.store import load_reading_lookups, save_reading_lookups

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, reading_lookups CASCADE"

URL = "https://example.com/a.pdf"
OTHER_URL = "https://example.com/b.pdf"


def attorney(first: str, last: str, email=None, search_query: str = "a question",
             email_source: str = "", email_check: str = "") -> dict:
    return {
        "first_name": first,
        "last_name": last,
        "email": email,
        "search_query": search_query,
        "email_source": email_source,
        "email_check": email_check,
        "needs_email_search": True,
    }


class BrokenPool:
    def connection(self):
        raise psycopg.OperationalError("the database is gone")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestReadingLookups(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])

    def rows(self) -> list:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT url, first_name, last_name, search_query, email, email_source, email_check "
                "FROM reading_lookups ORDER BY url, first_name, last_name"
            ).fetchall()

    def test_found_and_not_found_answers_come_back_by_name(self):
        attorneys = [
            attorney("Ana", "Ruiz", email="ana@example-firm.test", email_source="lookup",
                     email_check="domain matches firm"),
            attorney("Dee", "Okafor", search_query="another question"),
        ]

        saved, error = save_reading_lookups(self.pool, URL, attorneys)
        found, load_error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertTrue(saved)
        self.assertIsNone(load_error)
        self.assertEqual(set(found), {("ana", "ruiz"), ("dee", "okafor")})
        self.assertEqual(found[("ana", "ruiz")]["email"], "ana@example-firm.test")
        self.assertEqual(found[("ana", "ruiz")]["email_source"], "lookup")
        self.assertEqual(found[("dee", "okafor")]["email"], "")

    def test_name_keys_ignore_case_and_spaces(self):
        save_reading_lookups(self.pool, URL, [attorney(" ANA ", " RUIZ ", email="ana@x.test")])

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(list(found), [("ana", "ruiz")])

    def test_an_attorney_without_a_query_or_a_usable_name_is_not_saved(self):
        attorneys = [
            attorney("Ana", "Ruiz", email="ana@x.test", search_query=""),
            attorney("Dee", "O", search_query="a question"),
            attorney("Bo", "Li", search_query=""),
        ]

        saved, error = save_reading_lookups(self.pool, URL, attorneys)

        self.assertIsNone(error)
        self.assertTrue(saved)
        self.assertEqual(self.rows(), [])

    def test_an_email_is_never_replaced_by_a_blank_answer(self):
        save_reading_lookups(self.pool, URL, [attorney("Ana", "Ruiz", email="ana@x.test")])

        save_reading_lookups(self.pool, URL, [attorney("Ana", "Ruiz", search_query="asked again")])

        found, error = load_reading_lookups(self.pool, URL)
        self.assertIsNone(error)
        self.assertEqual(found[("ana", "ruiz")]["email"], "ana@x.test")

    def test_a_blank_answer_is_replaced_by_an_email(self):
        save_reading_lookups(self.pool, URL, [attorney("Ana", "Ruiz")])

        save_reading_lookups(self.pool, URL, [
            attorney("Ana", "Ruiz", email="ana@x.test", email_source="lookup"),
        ])

        found, error = load_reading_lookups(self.pool, URL)
        self.assertIsNone(error)
        self.assertEqual(found[("ana", "ruiz")]["email"], "ana@x.test")
        self.assertEqual(found[("ana", "ruiz")]["email_source"], "lookup")

    def test_a_last_name_alone_comes_back_with_an_empty_first_name(self):
        save_reading_lookups(self.pool, URL, [attorney("", "Ruiz", email="ruiz@x.test")])

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(found[("", "ruiz")]["email"], "ruiz@x.test")

    def test_names_with_spaces_come_back_under_the_same_key(self):
        people = (
            attorney("John", "Smith Jr.", email="smith@x.test"),
            attorney("Mary Ann", "Ruiz", email="ruiz@x.test"),
            attorney("Mary Ann", "Van Dyke", email="dyke@x.test"),
        )
        save_reading_lookups(self.pool, URL, list(people))

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(set(found), {name_key(person) for person in people})
        self.assertEqual(found[("john", "smith jr.")]["email"], "smith@x.test")

    def test_two_people_whose_names_read_the_same_are_two_answers(self):
        save_reading_lookups(self.pool, URL, [
            attorney("Ana", "De Ruiz", email="one@x.test"),
            attorney("Ana De", "Ruiz", email="two@x.test"),
        ])

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(found[("ana", "de ruiz")]["email"], "one@x.test")
        self.assertEqual(found[("ana de", "ruiz")]["email"], "two@x.test")

    def test_every_saved_field_comes_back(self):
        save_reading_lookups(self.pool, URL, [
            attorney("Ana", "Ruiz", email="ana@x.test", search_query="who is ana",
                     email_source="lookup", email_check="generic inbox"),
        ])

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertEqual(found, {("ana", "ruiz"): {
            "email": "ana@x.test", "search_query": "who is ana", "email_source": "lookup",
            "email_check": "generic inbox",
        }})

    def test_two_urls_are_two_answers(self):
        save_reading_lookups(self.pool, URL, [attorney("Ana", "Ruiz", email="one@x.test")])
        save_reading_lookups(self.pool, OTHER_URL, [attorney("Ana", "Ruiz", email="two@x.test")])

        first, error = load_reading_lookups(self.pool, URL)
        second, other_error = load_reading_lookups(self.pool, OTHER_URL)

        self.assertIsNone(error)
        self.assertIsNone(other_error)
        self.assertEqual(first[("ana", "ruiz")]["email"], "one@x.test")
        self.assertEqual(second[("ana", "ruiz")]["email"], "two@x.test")

    def test_spaces_around_the_url_are_ignored(self):
        save_reading_lookups(self.pool, f" {URL} ", [attorney("Ana", "Ruiz", email="ana@x.test")])

        found, error = load_reading_lookups(self.pool, URL)

        self.assertIsNone(error)
        self.assertIn(("ana", "ruiz"), found)

    def test_a_url_without_rows_is_a_miss_not_an_error(self):
        found, error = load_reading_lookups(self.pool, URL)

        self.assertEqual((found, error), ({}, None))

    def test_schema_applied_twice_keeps_the_rows(self):
        save_reading_lookups(self.pool, URL, [attorney("Ana", "Ruiz", email="ana@x.test")])

        first, error = apply_schema(self.pool)
        second, second_error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertIsNone(second_error)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(len(self.rows()), 1)

    def test_a_database_error_on_save_is_an_error_value(self):
        saved, error = save_reading_lookups(BrokenPool(), URL, [attorney("Ana", "Ruiz")])

        self.assertIsNone(saved)
        self.assertTrue(error.startswith("db: "), error)

    def test_a_database_error_on_load_is_an_error_value(self):
        found, error = load_reading_lookups(BrokenPool(), URL)

        self.assertIsNone(found)
        self.assertTrue(error.startswith("db: "), error)


if __name__ == "__main__":
    unittest.main()
