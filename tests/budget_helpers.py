"""Shared fakes and database helpers for the monthly spending tests."""

from datetime import timedelta

TEST_DB_POOL_SIZE = 4


class FakeMonth:
    """Stands in for MonthBudget at the gate: it only says whether paid work has stopped."""

    def __init__(self, stopped: bool = False, stopped_by: str | None = None):
        self.stopped = stopped
        self.stopped_by = stopped_by
        self.error = None
        self.stop = None


def month_start(pool):
    """The first moment of the current month, 00:00 UTC, as the database says it."""

    with pool.connection() as conn:
        return conn.execute(
            "SELECT (date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"
        ).fetchone()[0]


def add_tool_cost(pool, cost: float, spent_at) -> None:
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO tool_costs (tool, cost, ok, created_at) VALUES ('test-tool', %s, true, %s)",
            (cost, spent_at),
        )


def add_reservation(pool, amount: float, note: str = "test", expired: bool = False,
                    unresolved: bool = False) -> int:
    """Write a reservation directly, for a state another process would leave behind."""

    expires = "now() - interval '1 second'" if expired else "now() + interval '15 minutes'"
    with pool.connection() as conn:
        row = conn.execute(
            f"INSERT INTO spending_reservations (amount, note, expires_at, unresolved) "
            f"VALUES (%s, %s, {expires}, %s) RETURNING id",
            (amount, note, unresolved),
        ).fetchone()
    return row[0]


def add_step_cost(pool, cost: float, spent_at, label: str) -> None:
    """A finished step whose end (started_at + duration_ms) is exactly spent_at."""

    started_at = spent_at - timedelta(seconds=1)
    with pool.connection() as conn:
        run_id = conn.execute(
            "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, status) "
            "VALUES (%s, 'Input', 'Output', 'expert-a', 'finished') RETURNING id",
            (f"sheet-{label}",),
        ).fetchone()[0]
        job_id = conn.execute(
            "INSERT INTO jobs (run_id, row_index, status) VALUES (%s, 2, 'done') RETURNING id",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
            "duration_ms, cost) VALUES (%s, %s, 1, 'extract', 'ok', %s, 1000, %s)",
            (run_id, job_id, started_at, cost),
        )
