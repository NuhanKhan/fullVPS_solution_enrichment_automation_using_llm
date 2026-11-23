import os
import unittest

from enrichment.run_lock import acquire_run_lock, release_run_lock

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open

RUN_ONE = 101
RUN_TWO = 102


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
