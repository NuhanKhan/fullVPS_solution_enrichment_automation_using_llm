import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import psycopg
from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment import pipeline
from enrichment.job_queue import claim_job, finish_job, finish_run, run_progress
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.steps import StepRecorder

PROGRESS_EVERY_JOBS = 25


class CostGate:
    """A dollars total and its limit, shared by the runs of one job board.

    A board uses one gate for all its files, so the --max-cost total is the whole board's.
    run_workers makes its own gate when none is passed, which is the single run case.
    """

    def __init__(self, max_cost: float | None):
        self.max_cost = max_cost
        self.spent = 0.0
        self.lock = threading.Lock()

    def total(self) -> float:
        with self.lock:
            return self.spent

    def add(self, cost: float) -> None:
        with self.lock:
            self.spent += cost

    def reached(self, projected: float) -> bool:
        return self.max_cost is not None and projected >= self.max_cost


def run_workers(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI, prompts: dict,
                expert: str, run_id: int, workers: int, lookup_enabled: bool, redo_changed: bool,
                max_cost: float | None, on_progress: Callable[[int, int], None] | None = None,
                gate: CostGate | None = None,
                lock_connection: psycopg.Connection | None = None,
                make_row_worker: Callable[[], Callable[[dict, object], tuple[list[dict], float]]] | None = None
                ) -> tuple[dict | None, str | None]:
    """Process the queued jobs of a run with `workers` threads.

    Each worker claims one job at a time, runs pipeline.process_row on its input row, and finishes the job.
    The cost is a shared total behind a lock. A worker also reserves the jobs still running at the average
    cost of the rows done so far, so with a max_cost the workers stop claiming before the total passes it;
    the jobs already started finish and the run ends "stopped". The Google Sheets client is never used here.

    The process holds the run's advisory lock while it works, so a resume can requeue working jobs safely
    and a second process is refused. A resume takes the lock first and passes it in as lock_connection;
    then this function does not release it. When this function takes the lock itself, it always releases it.

    A job board passes one CostGate to every file it runs, so the limit is the board's total. on_progress
    is called after every finished job with (all done jobs of the run, total jobs) and is behind no lock
    of ours: the caller decides how often to write. On a resume the done count starts from the jobs that
    were already finished, not from this session's work.

    make_row_worker, when given, is called once at the start of each worker thread and returns the
    function that processes one row. A match run needs it because a requests.Session is not thread
    safe, so every thread builds its own Jev session and engine. Without it, the row is processed by
    pipeline.process_row as before. A factory that raises ends that thread before it claims a job, so
    no job is lost: the jobs stay queued and the run ends stopped.

    Returns (summary, None) or (None, error) when the database fails or another process holds the run.
    """

    owns_lock = lock_connection is None
    if owns_lock:
        lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
        if error:
            return (None, error)

    try:
        progress, error = run_progress(pool, run_id)
        if error:
            return (None, error)
        done_before = progress["done"]
        total_jobs = progress["queued"] + progress["working"] + progress["done"]
        if gate is None:
            gate = CostGate(max_cost)

        lock = threading.Lock()
        state = {"spent": 0.0, "processed": 0, "failed": 0, "warnings": 0, "in_flight": 0}
        errors = []

        def reserve_job() -> bool:
            """Count this worker as in flight, unless max_cost says the run (or the board) is done."""

            with lock:
                average = 0.0
                if state["processed"] > 0:
                    average = state["spent"] / state["processed"]
                projected = gate.total() + state["in_flight"] * average
                if gate.reached(projected):
                    return False
                state["in_flight"] += 1
                return True

        def count_output(output_rows: list[dict], cost: float) -> tuple[int, float]:
            with lock:
                state["in_flight"] -= 1
                state["spent"] += cost
                state["processed"] += 1
                if pipeline.row_failed(output_rows):
                    state["failed"] += 1
                if pipeline.row_warned(output_rows):
                    state["warnings"] += 1
                return state["processed"], state["spent"]

        def count_worker_error(cost: float) -> int:
            with lock:
                state["in_flight"] -= 1
                state["spent"] += cost
                state["processed"] += 1
                state["failed"] += 1
                return state["processed"]

        def report_progress(processed: int, spent: float) -> None:
            done = done_before + processed
            if done % PROGRESS_EVERY_JOBS == 0:
                logging.info(f"{done}/{total_jobs} jobs done, ${spent:.4f} so far")
            if on_progress is not None:
                on_progress(done, total_jobs)

        def default_row_worker(input_row: dict, steps, no_ocr: bool = False) -> tuple[list[dict], float]:
            return pipeline.process_row(
                pool, mistral_client, openrouter_client, prompts, expert,
                input_row, lookup_enabled, redo_changed, steps=steps, no_ocr=no_ocr,
            )

        def worker() -> None:
            if make_row_worker is None:
                row_worker = default_row_worker
            else:
                try:
                    row_worker = make_row_worker()
                except Exception:
                    logging.exception(f"run {run_id}: the row worker could not be made, this worker stops")
                    return

            while True:
                if not reserve_job():
                    return
                job, error = claim_job(pool, run_id)
                if error is not None:
                    with lock:
                        state["in_flight"] -= 1
                        errors.append(error)
                    return
                if job is None:
                    with lock:
                        state["in_flight"] -= 1
                    return

                row_index = job["row_index"]
                recorder = StepRecorder(pool, job["run_id"], job["id"], job["attempt"])
                try:
                    if make_row_worker is None:
                        output_rows, cost = row_worker(job["input_row"], recorder, job.get("no_ocr", False))
                    else:
                        output_rows, cost = row_worker(job["input_row"], recorder)
                # One buggy row must not stop the other workers.
                except Exception:
                    logging.exception(f"row {row_index}: worker failed: {job['input_row']}")
                    _, finish_error = finish_job(pool, job["id"], None, recorder.spent, "worker: row failed")
                    if finish_error:
                        logging.error(f"row {row_index}: {finish_error}")
                    processed = count_worker_error(recorder.spent)
                    gate.add(recorder.spent)
                    with lock:
                        spent = state["spent"]
                    report_progress(processed, spent)
                    continue

                _, finish_error = finish_job(pool, job["id"], output_rows, cost,
                                             pipeline.row_error(output_rows))
                if finish_error:
                    logging.error(f"row {row_index}: {finish_error}")
                processed, spent = count_output(output_rows, cost)
                gate.add(cost)
                report_progress(processed, spent)

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"run{run_id}") as executor:
            futures = [executor.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()

        progress, error = run_progress(pool, run_id)
        if error:
            return (None, error)
        remaining = progress["queued"] + progress["working"]
        status = "finished" if remaining == 0 else "stopped"
        _, error = finish_run(pool, run_id, status)
        if error:
            return (None, error)

        if errors:
            return (None, errors[0])

        summary = {
            "run_id": run_id,
            "processed": state["processed"],
            "failed": state["failed"],
            "warnings": state["warnings"],
            "cost_usd": round(state["spent"], 4),
            "stopped_early": remaining > 0,
            "jobs_left": remaining,
        }
        return (summary, None)
    finally:
        if owns_lock:
            release_run_lock(lock_connection)
