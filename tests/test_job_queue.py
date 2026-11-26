import os
import threading
import unittest

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.job_queue import (
    add_jobs,
    claim_job,
    create_run,
    finish_job,
    finish_run,
    get_run,
    requeue_working,
    run_jobs,
    run_output,
    run_progress,
    set_run_output_tab,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 12
BAD_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/nothing"  # port 1 is never open
BAD_DB_TIMEOUT = 0.5  # seconds to wait before the pool gives up

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

WORKER_COUNT = 8
JOB_COUNT = 50
FIRST_ROW_INDEX = 2


def make_rows(count: int) -> list[dict]:
    rows = []
    for row_index in range(FIRST_ROW_INDEX, FIRST_ROW_INDEX + count):
        rows.append({"row_index": row_index, "value": f"row-{row_index}"})
    return rows


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestQueue(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.run_id = self.make_run()

    def tearDown(self):
        self.pool.close()

    def make_run(self, expert: str = "expert") -> int:
        run_id, error = create_run(self.pool, "sheet", "Input", "Output", expert, {"lookup": True})
        self.assertIsNone(error)
        return run_id

    def add_rows(self, count: int) -> int:
        added, error = add_jobs(self.pool, self.run_id, make_rows(count))
        self.assertIsNone(error)
        return added

    def test_create_run_and_add_jobs_counts_rows(self):
        added = self.add_rows(3)

        self.assertEqual(added, 3)
        job, error = claim_job(self.pool, self.run_id)
        self.assertIsNone(error)
        self.assertEqual(job["input_row"], {"row_index": 2, "value": "row-2"})

    def test_add_jobs_with_empty_list_returns_zero(self):
        added, error = add_jobs(self.pool, self.run_id, [])

        self.assertIsNone(error)
        self.assertEqual(added, 0)

    def test_get_run_returns_the_stored_run(self):
        run, error = get_run(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(run["id"], self.run_id)
        self.assertEqual(run["sheet_id"], "sheet")
        self.assertEqual(run["input_tab"], "Input")
        self.assertEqual(run["output_tab"], "Output")
        self.assertEqual(run["expert"], "expert")
        self.assertEqual(run["settings"], {"lookup": True})
        self.assertEqual(run["status"], "running")

    def test_get_run_of_unknown_id_is_none(self):
        run, error = get_run(self.pool, 999999)

        self.assertIsNone(run)
        self.assertIsNone(error)

    def test_set_output_tab_replaces_the_tab_stored_on_the_run(self):
        changed, error = set_run_output_tab(self.pool, self.run_id, "Output run 7")

        self.assertIsNone(error)
        self.assertTrue(changed)
        run, get_error = get_run(self.pool, self.run_id)
        self.assertIsNone(get_error)
        self.assertEqual(run["output_tab"], "Output run 7")

    def test_claim_takes_lowest_row_first(self):
        self.add_rows(3)

        first, first_error = claim_job(self.pool, self.run_id)
        second, second_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(first_error)
        self.assertIsNone(second_error)
        self.assertEqual(first["row_index"], 2)
        self.assertEqual(second["row_index"], 3)

    def test_claim_counts_attempts(self):
        self.add_rows(1)

        job, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(job["run_id"], self.run_id)
        self.assertEqual(job["attempt"], 1)

    def test_requeued_job_gets_the_next_attempt(self):
        self.add_rows(1)
        first, _ = claim_job(self.pool, self.run_id)
        requeue_working(self.pool, self.run_id)

        second, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(first["attempt"], 1)
        self.assertEqual(second["attempt"], 2)

    def test_claim_returns_none_when_queue_is_empty(self):
        job, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertIsNone(job)

    def test_claim_is_scoped_to_the_run(self):
        other_run_id = self.make_run("other-expert")
        add_jobs(self.pool, other_run_id, [{"row_index": 2, "value": "other"}])
        self.add_rows(1)

        job, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(job["input_row"], {"row_index": 2, "value": "row-2"})

    def test_two_workers_never_get_the_same_job(self):
        self.add_rows(JOB_COUNT)
        claimed = []
        errors = []
        lock = threading.Lock()

        def worker():
            while True:
                job, error = claim_job(self.pool, self.run_id)
                if error is not None:
                    with lock:
                        errors.append(error)
                    return
                if job is None:
                    return
                with lock:
                    claimed.append(job["row_index"])

        threads = [threading.Thread(target=worker) for _ in range(WORKER_COUNT)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(sorted(claimed), list(range(FIRST_ROW_INDEX, FIRST_ROW_INDEX + JOB_COUNT)))

    def test_finished_job_is_not_claimed_again(self):
        self.add_rows(1)
        job, _ = claim_job(self.pool, self.run_id)
        finished, finish_error = finish_job(self.pool, job["id"], [], 0.5, None)

        again, claim_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(finish_error)
        self.assertTrue(finished)
        self.assertIsNone(claim_error)
        self.assertIsNone(again)

    def test_requeue_working_puts_a_job_back_right_away(self):
        self.add_rows(1)
        claimed, _ = claim_job(self.pool, self.run_id)

        requeued, requeue_error = requeue_working(self.pool, self.run_id)
        claimed_again, claim_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(requeue_error)
        self.assertEqual(requeued, 1)
        self.assertIsNone(claim_error)
        self.assertEqual(claimed_again["row_index"], claimed["row_index"])

    def test_requeue_working_leaves_done_jobs_alone(self):
        self.add_rows(2)
        first, _ = claim_job(self.pool, self.run_id)
        finish_job(self.pool, first["id"], [{"name": "a"}], 0.25, None)
        second, _ = claim_job(self.pool, self.run_id)

        requeued, requeue_error = requeue_working(self.pool, self.run_id)
        jobs, jobs_error = run_jobs(self.pool, self.run_id)
        claimed_again, claim_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(requeue_error)
        self.assertEqual(requeued, 1)
        self.assertIsNone(jobs_error)
        self.assertEqual(jobs[0]["output_rows"], [{"name": "a"}])
        self.assertIsNone(claim_error)
        self.assertEqual(claimed_again["id"], second["id"])

    def test_run_progress_counts_and_sums_cost(self):
        self.add_rows(3)
        done_job, _ = claim_job(self.pool, self.run_id)
        finish_job(self.pool, done_job["id"], [], 0.25, None)
        claim_job(self.pool, self.run_id)

        progress, error = run_progress(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(progress["queued"], 1)
        self.assertEqual(progress["working"], 1)
        self.assertEqual(progress["done"], 1)
        self.assertAlmostEqual(progress["cost"], 0.25)

    def test_run_output_is_in_row_order_and_flattened(self):
        self.add_rows(2)
        first, _ = claim_job(self.pool, self.run_id)
        second, _ = claim_job(self.pool, self.run_id)
        finish_job(self.pool, first["id"], [{"name": "a"}, {"name": "b"}], 0.1, None)
        finish_job(self.pool, second["id"], [{"name": "c"}], 0.2, None)

        output, error = run_output(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(output, [{"name": "a"}, {"name": "b"}, {"name": "c"}])

    def test_run_jobs_returns_input_output_and_error_in_row_order(self):
        self.add_rows(2)
        first, _ = claim_job(self.pool, self.run_id)
        second, _ = claim_job(self.pool, self.run_id)
        finish_job(self.pool, first["id"], [{"name": "a"}], 0.1, None)
        finish_job(self.pool, second["id"], None, 0.0, "worker: row failed")

        jobs, error = run_jobs(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(jobs, [
            {"output_rows": [{"name": "a"}], "input_row": {"row_index": 2, "value": "row-2"}, "error": None},
            {"output_rows": None, "input_row": {"row_index": 3, "value": "row-3"},
             "error": "worker: row failed"},
        ])

    def test_finish_run_sets_status_and_finished_at(self):
        finished, error = finish_run(self.pool, self.run_id, "finished")

        self.assertIsNone(error)
        self.assertTrue(finished)
        with self.pool.connection() as conn:
            status, finished_at = conn.execute(
                "SELECT status, finished_at FROM runs WHERE id = %s", (self.run_id,)
            ).fetchone()
        self.assertEqual(status, "finished")
        self.assertIsNotNone(finished_at)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestQueueErrors(unittest.TestCase):

    def test_queue_functions_return_db_error_when_database_is_down(self):
        bad_pool = ConnectionPool(BAD_DB_URL, min_size=0, max_size=1, timeout=BAD_DB_TIMEOUT, open=False)
        bad_pool.open()
        calls = {
            "create_run": lambda: create_run(bad_pool, "sheet", "Input", "Output", "expert", {}),
            "add_jobs": lambda: add_jobs(bad_pool, 1, [{"row_index": 2}]),
            "claim_job": lambda: claim_job(bad_pool, 1),
            "finish_job": lambda: finish_job(bad_pool, 1, [], 0.0, None),
            "get_run": lambda: get_run(bad_pool, 1),
            "requeue_working": lambda: requeue_working(bad_pool, 1),
            "run_progress": lambda: run_progress(bad_pool, 1),
            "finish_run": lambda: finish_run(bad_pool, 1, "finished"),
            "set_run_output_tab": lambda: set_run_output_tab(bad_pool, 1, "Output run 1"),
            "run_output": lambda: run_output(bad_pool, 1),
            "run_jobs": lambda: run_jobs(bad_pool, 1),
        }
        try:
            for name, call in calls.items():
                with self.subTest(name=name):
                    result, error = call()
                    self.assertIsNone(result)
                    self.assertTrue(error.startswith("db: "))
        finally:
            bad_pool.close()


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestJobNoOcr(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.run_id, error = create_run(self.pool, "sheet", "Input", "Output", "expert", {})
        self.assertIsNone(error)

    def tearDown(self):
        self.pool.close()

    def test_add_jobs_stores_no_ocr_per_row_and_claim_gives_it_back(self):
        rows = [
            {"row_index": 2, "Complaint Link": "https://example.com/2.pdf"},
            {"row_index": 3, "Complaint Link": "https://example.com/3.pdf"},
        ]
        added, error = add_jobs(self.pool, self.run_id, rows, no_ocr_rows={2})
        self.assertIsNone(error)
        self.assertEqual(added, 2)

        first, first_error = claim_job(self.pool, self.run_id)
        second, second_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(first_error)
        self.assertIsNone(second_error)
        self.assertTrue(first["no_ocr"])
        self.assertFalse(second["no_ocr"])

    def test_a_job_added_without_the_argument_reads_as_no_ocr_false(self):
        added, error = add_jobs(self.pool, self.run_id, [{"row_index": 2}])
        self.assertIsNone(error)
        self.assertEqual(added, 1)

        job, claim_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(claim_error)
        self.assertFalse(job["no_ocr"])

    def test_an_old_job_row_reads_as_no_ocr_false(self):
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row) VALUES (%s, %s, %s)",
                (self.run_id, 2, Jsonb({"row_index": 2})),
            )

        job, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertFalse(job["no_ocr"])

    def test_input_row_is_exactly_the_sheet_row(self):
        sheet_row = {"row_index": 2, "Complaint Link": "https://example.com/2.pdf", "Claims": "Lemon Law Claims"}
        add_jobs(self.pool, self.run_id, [sheet_row], no_ocr_rows={2})

        job, error = claim_job(self.pool, self.run_id)

        self.assertIsNone(error)
        self.assertEqual(job["input_row"], sheet_row)
        self.assertNotIn("no_ocr", job["input_row"])

    def test_no_ocr_survives_a_requeue_and_the_next_claim(self):
        add_jobs(self.pool, self.run_id, [{"row_index": 2}], no_ocr_rows={2})
        first, _ = claim_job(self.pool, self.run_id)
        requeued, requeue_error = requeue_working(self.pool, self.run_id)

        second, claim_error = claim_job(self.pool, self.run_id)

        self.assertIsNone(requeue_error)
        self.assertEqual(requeued, 1)
        self.assertIsNone(claim_error)
        self.assertEqual(second["id"], first["id"])
        self.assertTrue(second["no_ocr"])

    def test_the_schema_can_be_applied_twice_on_a_table_with_rows(self):
        add_jobs(self.pool, self.run_id, [{"row_index": 2}], no_ocr_rows={2})

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        job, claim_error = claim_job(self.pool, self.run_id)
        self.assertIsNone(claim_error)
        self.assertTrue(job["no_ocr"])
