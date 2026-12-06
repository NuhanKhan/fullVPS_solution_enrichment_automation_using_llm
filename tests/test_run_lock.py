import os
import unittest
from unittest.mock import patch

import psycopg

from enrichment.run_lock import acquire_run_lock, acquire_run_locks, release_run_lock

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open

RUN_ONE = 101
RUN_TWO = 102


class ExplodingConnection:
    """A real connection whose first query fails, to reach the database error path."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, *arguments, **keywords):
        raise psycopg.OperationalError("statement timeout")

    def close(self):
        self.connection.close()


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunLock(unittest.TestCase):

    def test_lock_is_taken_when_free(self):
        connection, error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)

        self.assertIsNone(error)
        self.assertIsNotNone(connection)
        release_run_lock(connection)

    def test_second_process_is_refused(self):
        first, first_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)
        self.assertIsNone(first_error)
        self.addCleanup(release_run_lock, first)

        second, second_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)

        self.assertIsNone(second)
        self.assertIn("being worked on by another process", second_error)
        self.assertIn(f"run {RUN_ONE}", second_error)

    def test_lock_is_free_again_after_release(self):
        first, _ = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)
        release_run_lock(first)

        second, second_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)

        self.assertIsNone(second_error)
        self.assertIsNotNone(second)
        release_run_lock(second)

    def test_lock_is_free_again_when_the_connection_dies(self):
        first, _ = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)
        first.close()

        second, second_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)

        self.assertIsNone(second_error)
        self.assertIsNotNone(second)
        release_run_lock(second)

    def test_two_runs_do_not_block_each_other(self):
        one, one_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)
        two, two_error = acquire_run_lock(TEST_DATABASE_URL, RUN_TWO)

        self.addCleanup(release_run_lock, one)
        self.addCleanup(release_run_lock, two)
        self.assertIsNone(one_error)
        self.assertIsNone(two_error)
        self.assertIsNotNone(one)
        self.assertIsNotNone(two)

    def test_database_error_is_returned_not_raised(self):
        connection, error = acquire_run_lock(BAD_DB_URL, RUN_ONE)

        self.assertIsNone(connection)
        self.assertTrue(error.startswith("db: "))

    def test_a_busy_batch_closes_the_connection_it_opened(self):
        held, held_error = acquire_run_lock(TEST_DATABASE_URL, RUN_ONE)
        self.assertIsNone(held_error)
        self.addCleanup(release_run_lock, held)
        opened = []
        real_connect = psycopg.connect

        def tracking_connect(*arguments, **keywords):
            connection = real_connect(*arguments, **keywords)
            opened.append(connection)
            return connection

        with patch("enrichment.run_lock.psycopg.connect", side_effect=tracking_connect):
            connection, error = acquire_run_locks(TEST_DATABASE_URL, [RUN_ONE, RUN_TWO])

        self.assertIsNone(connection)
        self.assertIn(f"run {RUN_ONE} is being worked on by another process", error)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

    def test_a_batch_database_error_closes_the_connection_it_opened(self):
        opened = []
        real_connect = psycopg.connect

        def failing_connect(*arguments, **keywords):
            connection = real_connect(*arguments, **keywords)
            opened.append(connection)
            return ExplodingConnection(connection)

        with patch("enrichment.run_lock.psycopg.connect", side_effect=failing_connect):
            connection, error = acquire_run_locks(TEST_DATABASE_URL, [RUN_ONE])

        self.assertIsNone(connection)
        self.assertTrue(error.startswith("db: "))
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)
