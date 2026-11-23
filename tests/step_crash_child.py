"""Child process for the killed row test in test_runner.py.

Records the four steps a native row finishes, then dies with os._exit before the job can be
marked done. The rows the recorder already wrote must survive the kill.
"""

import os

from psycopg_pool import ConnectionPool

from enrichment.steps import StepRecorder, now_utc

EXIT_AFTER_EXTRACT = 7
EXTRACT_COST = 0.01


def main() -> None:
    db_url = os.environ["STEP_CRASH_DATABASE_URL"]
    run_id = int(os.environ["STEP_CRASH_RUN_ID"])
    job_id = int(os.environ["STEP_CRASH_JOB_ID"])
    attempt = int(os.environ["STEP_CRASH_ATTEMPT"])

    pool = ConnectionPool(db_url, min_size=1, max_size=1, open=False)
    pool.open()
    pool.wait()
    recorder = StepRecorder(pool, run_id, job_id, attempt)
    recorder.record("cache", "skipped", now_utc(), 1, 0.0, "no saved answer")
    recorder.record("download", "ok", now_utc(), 10, 0.0, "1,204 KB")
    recorder.record("native_text", "ok", now_utc(), 20, 0.0, "2 pages, 100 chars")
    recorder.record("extract", "ok", now_utc(), 30, EXTRACT_COST, "not_fit, 0 attorneys")
    os._exit(EXIT_AFTER_EXTRACT)


if __name__ == "__main__":
    main()
