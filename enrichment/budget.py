"""The two monthly amounts, what this month has spent, and the money held for calls in flight.

Every paid call takes a reservation before it starts. The reservation is a row in
spending_reservations, written in one transaction that locks the one spending_limits row, so two
commands cannot both take the last affordable dollars. The reservation is settled in the same
transaction as the durable cost (a job_steps row or a tool_costs row), so a dollar is counted
once: either the cost and the settle both commit, or neither does. A reservation whose cost could
not be written stays unresolved and stops all new paid work until it is reconciled.

The spending comes from v_spend and the time is always the database's, so a command on another
machine or in another session time zone counts the same dollars.
"""

import logging
import math
import threading

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import (
    BUDGET_RESERVATION_SECONDS,
    MONTHLY_ALERT_USD,
    MONTHLY_STOP_USD,
)

# The first moment of the current month, 00:00 UTC. now() AT TIME ZONE 'UTC' gives UTC wall time,
# date_trunc cuts that to the first day, and the second AT TIME ZONE turns it back into an instant.
MONTH_START_SQL = "(date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"

MONTH_SPENT_SQL = f"SELECT coalesce(sum(cost), 0) FROM v_spend WHERE spent_at >= {MONTH_START_SQL}"

LOAD_LIMITS_SQL = "SELECT alert_usd, stop_usd FROM spending_limits WHERE id = 1"

SAVE_LIMITS_SQL = (
    "INSERT INTO spending_limits (id, alert_usd, stop_usd, changed_at) "
    "VALUES (1, %s, %s, now()) "
    "ON CONFLICT (id) DO UPDATE SET alert_usd = EXCLUDED.alert_usd, "
    "stop_usd = EXCLUDED.stop_usd, changed_at = now()"
)

# One admission at a time: the limits row is locked until the reservation is written or refused.
RESERVE_LIMITS_SQL = "SELECT alert_usd, stop_usd FROM spending_limits WHERE id = 1 FOR UPDATE"
# An expired hold is not thrown away: its call may have been billed, so it is kept and surfaced
# for reconciliation. Confirmed zero-cost work releases its hold at once instead.
EXPIRE_HOLDS_SQL = "UPDATE spending_reservations SET unresolved = true WHERE NOT unresolved AND expires_at <= now()"
HELD_SQL = "SELECT coalesce(sum(amount), 0) FROM spending_reservations"
# Spending and holds are read in one statement, so one admission never mixes an old amount with a
# hold that was settled in between.
MONTH_STATE_SQL = f"""
SELECT
    (SELECT coalesce(sum(cost), 0) FROM v_spend WHERE spent_at >= {MONTH_START_SQL}) AS spent,
    (SELECT coalesce(sum(amount), 0) FROM spending_reservations) AS held,
    (SELECT count(*) FROM spending_reservations WHERE unresolved) AS unresolved,
    (SELECT count(*) FROM spending_reservations
     WHERE NOT unresolved AND expires_at <= now()) AS expired
"""
INSERT_RESERVATION_SQL = (
    "INSERT INTO spending_reservations (amount, note, expires_at) "
    "VALUES (%s, %s, now() + make_interval(secs => %s)) RETURNING id"
)
DELETE_RESERVATION_SQL = "DELETE FROM spending_reservations WHERE id = %s"
UNRESOLVE_SQL = "UPDATE spending_reservations SET unresolved = true WHERE id = %s"
UNRESOLVED_ROWS_SQL = (
    "SELECT id, amount, note, created_at FROM spending_reservations WHERE unresolved ORDER BY id"
)
# One statement: the delete and the cost write commit together, and two operators cannot both
# count the same hold.
RECONCILE_SQL = """
WITH deleted AS (
    DELETE FROM spending_reservations WHERE unresolved RETURNING amount
)
INSERT INTO tool_costs (tool, cost, ok)
SELECT 'unresolved reservation', amount, false FROM deleted
"""

UNRESOLVED_MESSAGE = ("budget: an earlier paid call's cost could not be recorded, "
                      "no new paid work until it is reconciled")


def default_limits() -> dict:
    """The amounts in config.py, used when the table has no row yet."""

    return {"alert": MONTHLY_ALERT_USD, "stop": MONTHLY_STOP_USD}


def load_limits(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """The stored alert and stop amounts, or the config defaults when no row exists."""

    try:
        with pool.connection() as conn:
            row = conn.execute(LOAD_LIMITS_SQL).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load limits: {exc}"
    if row is None:
        return default_limits(), None
    return {"alert": float(row[0]), "stop": float(row[1])}, None


def amount_problem(value: object) -> str | None:
    """Why this value is not a dollar amount, or None when it is one."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "budget: alert and stop must be numbers"
    if not math.isfinite(value):
        return "budget: alert and stop must be finite numbers"
    if value < 0:
        return "budget: alert and stop must be zero or more"
    return None


def save_limits(pool: ConnectionPool, alert: float, stop: float) -> tuple[bool | None, str | None]:
    """Store both amounts, after refusing anything that is not a usable pair."""

    for value in (alert, stop):
        problem = amount_problem(value)
        if problem is not None:
            return None, problem
    if alert > stop:
        return None, "budget: alert must not be more than stop"

    try:
        with pool.connection() as conn:
            conn.execute(SAVE_LIMITS_SQL, (alert, stop))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: save limits: {exc}"
    return True, None


def month_spent(pool: ConnectionPool) -> tuple[float | None, str | None]:
    """Dollars spent since the first day of the current month, 00:00 UTC."""

    try:
        with pool.connection() as conn:
            row = conn.execute(MONTH_SPENT_SQL).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: month spent: {exc}"
    return float(row[0]), None


def month_held(pool: ConnectionPool) -> tuple[float | None, str | None]:
    """Dollars held by reservations of calls that have not recorded their cost yet."""

    try:
        with pool.connection() as conn:
            row = conn.execute(HELD_SQL).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: month held: {exc}"
    return float(row[0]), None


def month_state(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """Spent and held dollars in one snapshot, so an admission never counts a mixed pair."""

    try:
        with pool.connection() as conn:
            row = conn.execute(MONTH_STATE_SQL).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: month state: {exc}"
    return {"spent": float(row[0]), "held": float(row[1]), "unresolved": int(row[2]),
            "expired": int(row[3])}, None


def stop_message(stop: float, spent: float) -> str:
    return (f"budget: this month's stop amount of ${stop:.2f} is reached "
            f"(${spent:.2f} spent or held), nothing was started")


def check_month(pool: ConnectionPool, expire_holds: bool = True) -> tuple[dict | None, str | None]:
    """Refuse to start paid work at the stop amount, and warn once over the alert amount.

    Held reservations count as money about to be spent, so two commands cannot both start on the
    last affordable dollars. A real run expires old holds (a write); a dry run passes
    expire_holds=False and only reads, so looking at the budget never changes it. Returns
    {"spent", "held", "alert", "stop"} when work may start.
    """

    if expire_holds:
        try:
            with pool.connection() as conn:
                conn.execute(EXPIRE_HOLDS_SQL)
                row = conn.execute(MONTH_STATE_SQL).fetchone()
        except (psycopg.Error, PoolTimeout) as exc:
            return None, f"db: month state: {exc}"
        state = {"spent": float(row[0]), "held": float(row[1]), "unresolved": int(row[2]),
                 "expired": int(row[3])}
    else:
        state, error = month_state(pool)
        if error:
            return None, error
    limits, error = load_limits(pool)
    if error:
        return None, error

    spent = state["spent"]
    held = state["held"]
    if state["unresolved"]:
        return None, UNRESOLVED_MESSAGE
    if state["expired"]:
        message = (f"budget: {state['expired']} reservation(s) have expired, no new paid work "
                   "until they are reconciled")
        logging.warning(message)
        return None, message

    committed = spent + held
    if committed >= limits["alert"]:
        logging.warning(f"this month: ${committed:.2f} spent or held, "
                        f"the alert amount is ${limits['alert']:.2f}")
    if committed >= limits["stop"]:
        return None, stop_message(limits["stop"], committed)

    logging.info(f"this month: ${spent:.2f} of ${limits['stop']:.2f} spent")
    return {"spent": spent, "held": held, "alert": limits["alert"], "stop": limits["stop"]}, None


class MonthBudget:
    """The month's shared admission point, used by every thread and every command.

    `reserve` locks the limits row, counts what v_spend says and what other reservations hold, and
    writes a reservation only when the call still fits under the stop amount. `settle` is used only
    when the durable cost could not be written: the reservation then stays unresolved and every
    later `reserve` refuses until it is reconciled. A reservation left by a killed process expires
    after BUDGET_RESERVATION_SECONDS and is kept as unresolved, so its unknown bill is not lost.
    """

    def __init__(self, pool: ConnectionPool):
        self.pool = pool
        self.lock = threading.Lock()
        self.stopped = False
        self.stopped_by = None
        self.error = None
        self.stop = None
        self.warned = False

    def reserve(self, amount: float, note: str = "") -> tuple[int | None, str | None]:
        """Take this many dollars for one paid call, or refuse with the reason.

        (id, None) on success, (None, "budget: ..." or "db: ...") when nothing may be paid.
        """

        if amount <= 0:
            return (0, None)
        try:
            with self.pool.connection() as conn:
                limits = conn.execute(RESERVE_LIMITS_SQL).fetchone()
                if limits is None:
                    raise psycopg.OperationalError("spending_limits has no row")
                conn.execute(EXPIRE_HOLDS_SQL)
                state = conn.execute(MONTH_STATE_SQL).fetchone()
                if int(state[2]):
                    self.mark_stopped("database", UNRESOLVED_MESSAGE)
                    return (None, UNRESOLVED_MESSAGE)
                spent = float(state[0])
                held = float(state[1])
                alert = float(limits[0])
                stop = float(limits[1])
                if spent + held + amount >= stop:
                    message = stop_message(stop, spent + held)
                    self.stop = stop
                    self.mark_stopped("month", message)
                    return (None, message)
                row = conn.execute(
                    INSERT_RESERVATION_SQL, (amount, note, BUDGET_RESERVATION_SECONDS)
                ).fetchone()
                if spent + held >= alert and not self.warned:
                    logging.warning(f"this month: ${spent + held:.2f} spent or held, "
                                    f"the alert amount is ${alert:.2f}")
                    self.warned = True
                return (row[0], None)
        except (psycopg.Error, PoolTimeout) as exc:
            message = f"db: reserve: {exc}"
            self.mark_stopped("database", message)
            return (None, message)

    def settle(self, reservation_id: int | None, recorded: bool) -> tuple[bool | None, str | None]:
        """Delete a reservation whose cost is durable, or keep it unresolved when it is not."""

        if not reservation_id:
            return (True, None)
        try:
            with self.pool.connection() as conn:
                if recorded:
                    conn.execute(DELETE_RESERVATION_SQL, (reservation_id,))
                else:
                    conn.execute(UNRESOLVE_SQL, (reservation_id,))
        except (psycopg.Error, PoolTimeout) as exc:
            message = f"db: settle reservation: {exc}"
            self.mark_stopped("database", message)
            return (None, message)

        if not recorded:
            self.mark_stopped("database", UNRESOLVED_MESSAGE)
        return (True, None)

    def mark_stopped(self, reason: str, message: str) -> None:
        """Remember the first reason no more paid work may start, once."""

        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            self.stopped_by = reason
            self.error = message


def unresolved_reservations(pool: ConnectionPool) -> tuple[list[dict] | None, str | None]:
    """The reservations whose cost could not be recorded, oldest first."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(UNRESOLVED_ROWS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: unresolved reservations: {exc}"

    reservations = []
    for row in rows:
        reservations.append({
            "id": row[0],
            "amount": float(row[1]),
            "note": row[2],
            "created_at": row[3],
        })
    return reservations, None


def reconcile_unresolved(pool: ConnectionPool) -> tuple[int | None, str | None]:
    """Count every unresolved reservation as spent at its reserved amount, then release it.

    The real bill is unknown, so the reserved amount is the safe amount to count. One transaction:
    the tool_costs rows and the deletes commit together.
    """

    try:
        with pool.connection() as conn:
            cursor = conn.execute(RECONCILE_SQL)
            count = cursor.rowcount
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: reconcile reservations: {exc}"
    return count, None
