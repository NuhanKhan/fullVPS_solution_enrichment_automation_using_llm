"""Child process for the killed retry test in test_retry.py.

Puts the failed jobs back in the queue, claims one, then dies before it can be finished. The old
output rows and error must survive, and a resume must pick the working job up.
"""

import os

from psycopg_pool import ConnectionPool

from enrichment.job_queue import claim_job, start_retry

EXIT_AFTER_CLAIM = 7


def main() -> None:
    db_url = os.environ["RETRY_CRASH_DATABASE_URL"]
    run_id = int(os.environ["RETRY_CRASH_RUN_ID"])
    job_ids = [int(value) for value in os.environ["RETRY_CRASH_JOB_IDS"].split(",")]

    pool = ConnectionPool(db_url, min_size=1, max_size=1, open=False)
    pool.open()
    pool.wait()
    queued, _ = start_retry(pool, run_id, job_ids)
    if queued is None:
        os._exit(1)
    claimed, _ = claim_job(pool, run_id)
    if claimed is None or claimed["id"] not in job_ids:
        os._exit(2)
    os._exit(EXIT_AFTER_CLAIM)


if __name__ == "__main__":
    main()
