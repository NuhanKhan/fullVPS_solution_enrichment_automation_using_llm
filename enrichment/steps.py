"""Record what each step of a complaint did, when it ended.

A step row is written when the step ends, not when the row ends, so a killed run still shows
what was already paid for. Recording is best effort: a database error is logged and swallowed,
because the result of the row must never depend on it.
"""

import logging
import re
import time
from datetime import UTC, datetime

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.budget import DELETE_RESERVATION_SQL
from enrichment.config import STEP_DETAIL_MAX_CHARS

RECORD_STEP_SQL = (
    "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, duration_ms, cost, detail, "
    "provider, tokens_in, tokens_out, tokens_reasoning) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

# Anything that looks like an email address, so a detail never holds one.
EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def now_utc() -> datetime:
    """The moment a step started, as a timezone aware UTC time."""

    return datetime.now(UTC)


def elapsed_ms(started: float) -> int:
    """Whole milliseconds since a time.monotonic() reading."""

    return int((time.monotonic() - started) * 1000)


def clean_detail(text: str) -> str:
    """One line, at most STEP_DETAIL_MAX_CHARS, with every email address replaced."""

    one_line = " ".join(text.split())
    return EMAIL_IN_TEXT.sub("<email>", one_line)[:STEP_DETAIL_MAX_CHARS]


def meta_values(meta: dict | None) -> tuple:
    """The provider and token columns of a step, with empty values when no AI call made it."""

    values = meta or {}
    return (
        values.get("provider", ""),
        values.get("tokens_in", 0),
        values.get("tokens_out", 0),
        values.get("tokens_reasoning", 0),
    )


class NoSteps:
    """The default recorder: every caller has one, and it does nothing."""

    last_failed = False
    budget_stopped = False

    def record(self, step: str, status: str, started_at: datetime, duration_ms: int,
               cost: float = 0.0, detail: str = "", meta: dict | None = None,
               reservation: int | None = None) -> None:
        return None


NO_STEPS = NoSteps()


class StepRecorder:
    """Writes one job_steps row per finished step of one claimed job."""

    def __init__(self, pool: ConnectionPool, run_id: int, job_id: int, attempt: int):
        self.pool = pool
        self.run_id = run_id
        self.job_id = job_id
        self.attempt = attempt
        # What this attempt paid so far, kept even when a step cannot be written: a row that crashes
        # returns no cost, and the cost limit must still see the money.
        self.spent = 0.0
        # True when the last record could not be written, so the caller keeps its reservation
        # unresolved instead of releasing money that is not in the database.
        self.last_failed = False
        # True when a paid call of this job was refused by the month's stop amount. The job then
        # goes back to the queue, so a resume continues it without paying for its saved work.
        self.budget_stopped = False

    def record(self, step: str, status: str, started_at: datetime, duration_ms: int,
               cost: float = 0.0, detail: str = "", meta: dict | None = None,
               reservation: int | None = None) -> None:
        """Write the step and settle its reservation in one transaction.

        Either both the cost and the settle commit, or neither does. A failed write leaves the
        reservation held, and the caller marks it unresolved.
        """

        self.spent += cost
        self.last_failed = False
        try:
            with self.pool.connection() as conn:
                conn.execute(RECORD_STEP_SQL, (
                    self.run_id, self.job_id, self.attempt, step, status,
                    started_at, duration_ms, cost, clean_detail(detail), *meta_values(meta),
                ))
                if reservation:
                    conn.execute(DELETE_RESERVATION_SQL, (reservation,))
        except (psycopg.Error, PoolTimeout) as exc:
            self.last_failed = True
            logging.warning(f"run {self.run_id} job {self.job_id}: step {step} not recorded: {exc}")
