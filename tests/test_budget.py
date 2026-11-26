import math
import os
import threading
import unittest
from datetime import timedelta

import psycopg
from psycopg_pool import ConnectionPool

from enrichment.budget import MonthBudget, save_limits
from enrichment.db import apply_schema
from enrichment.runner import CostGate
from enrichment.store import record_tool_cost
from tests.budget_helpers import (
    TEST_DB_POOL_SIZE,
    FakeMonth,
    add_reservation,
    add_step_cost,
    add_tool_cost,
    month_start,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, job_steps, jobs, "
    "runs, ocr_texts, extracts CASCADE"
)

DEFAULTS = {"alert": 1600.0, "stop": 2000.0}


class BrokenPool:

    def connection(self):
        raise psycopg.OperationalError("the database is gone")


class TestLimitValidation(unittest.TestCase):
    """The validation runs before the database is touched, so a bad amount needs no database."""

    def test_alert_above_stop_is_refused(self):
        result, error = save_limits(None, 200.0, 100.0)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("budget: "))
        self.assertIn("alert", error)

    def test_negative_amounts_are_refused(self):
        for alert, stop in ((-1.0, 10.0), (0.0, -10.0)):
            with self.subTest(alert=alert, stop=stop):
                result, error = save_limits(None, alert, stop)
                self.assertIsNone(result)
                self.assertTrue(error.startswith("budget: "))
                self.assertIn("zero", error)

    def test_nan_and_inf_are_refused(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                result, error = save_limits(None, value, 10.0)
                self.assertIsNone(result)
                self.assertTrue(error.startswith("budget: "))
                self.assertIn("finite", error)

    def test_text_is_not_a_number(self):
        result, error = save_limits(None, "1600", 2000.0)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("budget: "))
        self.assertIn("number", error)

    def test_true_is_not_a_number(self):
        result, error = save_limits(None, True, 10.0)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("budget: "))
        self.assertIn("number", error)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class BudgetDatabaseTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def limits(self) -> dict:
        from enrichment.budget import load_limits

        limits, error = load_limits(self.pool)
        self.assertIsNone(error)
        return limits

    def spent(self) -> float:
        from enrichment.budget import month_spent

        spent, error = month_spent(self.pool)
        self.assertIsNone(error)
        return spent

    def held(self) -> float:
        from enrichment.budget import month_held

        held, error = month_held(self.pool)
        self.assertIsNone(error)
        return held

    def add_tool_cost(self, cost: float, spent_at) -> None:
        add_tool_cost(self.pool, cost, spent_at)

    def add_step_cost(self, cost: float, spent_at, label: str = "a") -> None:
        add_step_cost(self.pool, cost, spent_at, label)

    def add_reservation(self, amount: float, **kwargs) -> int:
        return add_reservation(self.pool, amount, **kwargs)

    def month_start(self):
        return month_start(self.pool)

    def budget(self) -> MonthBudget:
        return MonthBudget(self.pool)


class TestLimits(BudgetDatabaseTestCase):

    def test_with_no_row_the_defaults_from_config_are_used(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM spending_limits")

        self.assertEqual(self.limits(), DEFAULTS)

    def test_a_stored_row_is_read_back(self):
        saved, error = save_limits(self.pool, 123.5, 456.5)

        self.assertIsNone(error)
        self.assertTrue(saved)
        self.assertEqual(self.limits(), {"alert": 123.5, "stop": 456.5})

    def test_saving_stores_both_amounts(self):
        saved, error = save_limits(self.pool, 1111.0, 2222.0)
        self.assertIsNone(error)
        self.assertTrue(saved)

        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT alert_usd, stop_usd FROM spending_limits WHERE id = 1"
            ).fetchone()

        self.assertEqual(float(row[0]), 1111.0)
        self.assertEqual(float(row[1]), 2222.0)

    def test_apply_schema_stores_the_defaults_when_no_row_exists(self):
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM spending_limits")

        apply_schema(self.pool)

        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT alert_usd, stop_usd FROM spending_limits WHERE id = 1"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((float(rows[0][0]), float(rows[0][1])), (1600.0, 2000.0))

    def test_applying_the_schema_twice_keeps_a_stored_row(self):
        saved, error = save_limits(self.pool, 777.0, 888.0)
        self.assertIsNone(error)
        self.assertTrue(saved)

        apply_schema(self.pool)
        apply_schema(self.pool)

        self.assertEqual(self.limits(), {"alert": 777.0, "stop": 888.0})

    def test_v_month_shows_this_months_spending_and_the_limits(self):
        saved, error = save_limits(self.pool, 111.0, 222.0)
        self.assertIsNone(error)
        self.assertTrue(saved)
        start = self.month_start()
        self.add_tool_cost(3.25, start + timedelta(seconds=1))

        with self.pool.connection() as conn:
            rows = conn.execute("SELECT month, spent, alert, stop FROM v_month").fetchall()

        self.assertEqual(len(rows), 1)
        month, spent, alert, stop = rows[0]
        self.assertEqual(month, start.date())
        self.assertEqual(float(spent), 3.25)
        self.assertEqual(float(alert), 111.0)
        self.assertEqual(float(stop), 222.0)


class TestMonthSpent(BudgetDatabaseTestCase):

    def test_a_call_one_second_before_the_first_is_not_this_month(self):
        start = self.month_start()
        self.add_tool_cost(40.0, start - timedelta(seconds=1))

        self.assertEqual(self.spent(), 0.0)

    def test_a_call_exactly_at_the_first_moment_is_this_month(self):
        start = self.month_start()
        self.add_tool_cost(1.0, start)

        self.assertEqual(self.spent(), 1.0)

    def test_a_call_one_second_after_the_first_is_this_month(self):
        start = self.month_start()
        self.add_tool_cost(2.5, start + timedelta(seconds=1))

        self.assertEqual(self.spent(), 2.5)

    def test_steps_and_tool_costs_both_count(self):
        start = self.month_start()
        self.add_step_cost(1.5, start + timedelta(seconds=1), "b")
        self.add_tool_cost(2.5, start + timedelta(minutes=5))
        self.add_step_cost(100.0, start - timedelta(seconds=1), "old-step")
        self.add_tool_cost(100.0, start - timedelta(seconds=1))

        self.assertEqual(self.spent(), 4.0)

    def test_no_spend_is_zero(self):
        self.assertEqual(self.spent(), 0.0)

    def test_a_session_time_zone_other_than_utc_gives_the_same_sum(self):
        start = self.month_start()
        self.add_step_cost(1.5, start + timedelta(seconds=1), "tz")
        self.add_tool_cost(2.5, start - timedelta(seconds=1))
        other = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=1,
                               kwargs={"options": "-c timezone=America/New_York"}, open=False)
        other.open()
        other.wait()
        self.addCleanup(other.close)

        from enrichment.budget import month_spent

        in_utc, error = month_spent(self.pool)
        self.assertIsNone(error)
        in_new_york, error = month_spent(other)

        self.assertIsNone(error)
        self.assertEqual(in_new_york, in_utc)


class TestMonthBudget(BudgetDatabaseTestCase):

    def test_a_reservation_is_written_and_counted_as_held(self):
        save_limits(self.pool, 0.0, 10.0)
        budget = self.budget()

        reservation, error = budget.reserve(2.5, "extract")

        self.assertIsNone(error)
        self.assertIsNotNone(reservation)
        self.assertEqual(self.held(), 2.5)
        self.assertEqual(self.spent(), 0.0)

    def test_the_last_affordable_dollars_go_to_one_command_only(self):
        save_limits(self.pool, 0.0, 1.0)
        self.add_tool_cost(0.6, self.month_start() + timedelta(seconds=1))
        second_pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=1, open=False)
        second_pool.open()
        second_pool.wait()
        self.addCleanup(second_pool.close)
        first = MonthBudget(self.pool)
        second = MonthBudget(second_pool)

        first_reservation, error = first.reserve(0.3, "matchmaker")
        second_reservation, second_error = second.reserve(0.3, "matchmaker")

        self.assertIsNone(error)
        self.assertIsNotNone(first_reservation)
        self.assertIsNone(second_reservation)
        self.assertTrue(second_error.startswith("budget: "))
        self.assertIn("stop amount", second_error)

    def test_a_call_that_would_reach_the_stop_exactly_is_refused(self):
        save_limits(self.pool, 0.0, 1.0)
        self.add_tool_cost(0.5, self.month_start() + timedelta(seconds=1))
        budget = self.budget()

        reservation, error = budget.reserve(0.5, "extract")

        self.assertIsNone(reservation)
        self.assertIn("stop amount", error)

    def test_commands_starting_together_take_only_the_affordable_reservations(self):
        save_limits(self.pool, 0.0, 1.0)
        barrier = threading.Barrier(8)
        taken = []
        lock = threading.Lock()
        pools = []

        def reserve() -> None:
            pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=1, open=False)
            pool.open()
            pool.wait()
            pools.append(pool)
            budget = MonthBudget(pool)
            barrier.wait()
            reservation, _error = budget.reserve(0.19, "command")
            if reservation:
                with lock:
                    taken.append(reservation)

        threads = [threading.Thread(target=reserve) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for pool in pools:
            pool.close()

        self.assertEqual(len(taken), 5)
        self.assertEqual(self.held(), 0.95)

    def test_simultaneous_reservations_never_pass_the_stop(self):
        save_limits(self.pool, 0.0, 1.0)
        budget = self.budget()
        taken = []
        lock = threading.Lock()

        def reserve() -> None:
            reservation, _error = budget.reserve(0.19, "worker")
            if reservation:
                with lock:
                    taken.append(reservation)

        threads = [threading.Thread(target=reserve) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(taken), 5)
        self.assertEqual(self.held(), 0.95)

    def test_a_settled_reservation_is_not_counted_twice(self):
        save_limits(self.pool, 0.0, 20.0)
        self.add_tool_cost(13.0, self.month_start() + timedelta(seconds=1))
        budget = self.budget()
        reservation, error = budget.reserve(3.0, "extract")
        self.assertIsNone(error)

        recorded, record_error = record_tool_cost(
            self.pool, "extract", 3.0, True, reservation=reservation,
        )

        self.assertIsNone(record_error)
        self.assertTrue(recorded)
        self.assertEqual(self.spent(), 16.0)
        self.assertEqual(self.held(), 0.0)
        second, second_error = budget.reserve(2.0, "extract")
        self.assertIsNone(second_error)
        self.assertIsNotNone(second)

    def test_an_expired_reservation_is_kept_for_reconciliation(self):
        from enrichment.budget import reconcile_unresolved, unresolved_reservations

        save_limits(self.pool, 0.0, 1.0)
        self.add_reservation(0.9, expired=True)
        budget = self.budget()

        reservation, error = budget.reserve(0.5, "extract")

        self.assertIsNone(reservation)
        self.assertIn("could not be recorded", error)
        self.assertEqual(budget.stopped_by, "database")
        unresolved, read_error = unresolved_reservations(self.pool)
        self.assertIsNone(read_error)
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["amount"], 0.9)

        cleared, reconcile_error = reconcile_unresolved(self.pool)
        self.assertIsNone(reconcile_error)
        self.assertEqual(cleared, 1)
        self.assertEqual(self.spent(), 0.9)

        later = self.budget()
        refused, refused_error = later.reserve(0.5, "extract")
        self.assertIsNone(refused)
        self.assertIn("stop amount", refused_error)

    def test_two_operators_reconcile_the_same_hold_once(self):
        from enrichment.budget import reconcile_unresolved

        self.add_reservation(0.9, unresolved=True)
        barrier = threading.Barrier(2)
        cleared = []
        lock = threading.Lock()

        def reconcile() -> None:
            barrier.wait()
            count, error = reconcile_unresolved(self.pool)
            with lock:
                cleared.append((count, error))

        threads = [threading.Thread(target=reconcile) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(count for count, _error in cleared), [0, 1])
        self.assertEqual(self.spent(), 0.9)
        self.assertEqual(self.held(), 0.0)
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT count(*) FROM tool_costs WHERE tool = 'unresolved reservation'"
            ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_confirmed_zero_cost_work_releases_the_reservation(self):
        save_limits(self.pool, 0.0, 10.0)
        budget = self.budget()
        reservation, error = budget.reserve(1.0, "ocr")
        self.assertIsNone(error)

        recorded, record_error = record_tool_cost(
            self.pool, "ocr", 0.0, True, reservation=reservation,
        )

        self.assertIsNone(record_error)
        self.assertTrue(recorded)
        self.assertEqual(self.held(), 0.0)
        self.assertEqual(self.count_tool_costs(), 0)

    def count_tool_costs(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM tool_costs").fetchone()[0]

    def test_spending_and_holds_are_read_in_one_snapshot(self):
        from enrichment.budget import HELD_SQL, MONTH_SPENT_SQL, month_state

        save_limits(self.pool, 0.0, 1.0)
        self.add_tool_cost(0.6, self.month_start() + timedelta(seconds=1))
        budget = self.budget()
        reservation, error = budget.reserve(0.3, "matchmaker")
        self.assertIsNone(error)

        with self.pool.connection() as conn:
            spent_before = float(conn.execute(MONTH_SPENT_SQL).fetchone()[0])
        record_tool_cost(self.pool, "matchmaker", 0.3, True, reservation=reservation)
        with self.pool.connection() as conn:
            held_after = float(conn.execute(HELD_SQL).fetchone()[0])

        self.assertEqual((spent_before, held_after), (0.6, 0.0))
        state, state_error = month_state(self.pool)
        self.assertIsNone(state_error)
        self.assertEqual((state["spent"], state["held"]), (0.9, 0.0))
        later = self.budget()
        refused, refused_error = later.reserve(0.3, "matchmaker")
        self.assertIsNone(refused)
        self.assertIn("stop amount", refused_error)

    def test_a_failed_cost_write_leaves_the_reservation_unresolved(self):
        save_limits(self.pool, 0.0, 10.0)
        budget = self.budget()
        reservation, error = budget.reserve(1.0, "extract")
        self.assertIsNone(error)

        settled, settle_error = budget.settle(reservation, recorded=False)
        refused, refused_error = budget.reserve(0.1, "extract")

        self.assertIsNone(settle_error)
        self.assertTrue(settled)
        self.assertIsNone(refused)
        self.assertIn("could not be recorded", refused_error)
        self.assertTrue(budget.stopped)
        self.assertEqual(budget.stopped_by, "database")

    def test_an_unresolved_reservation_blocks_another_command(self):
        save_limits(self.pool, 0.0, 10.0)
        self.add_reservation(1.0, unresolved=True)
        second_pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=1, open=False)
        second_pool.open()
        second_pool.wait()
        self.addCleanup(second_pool.close)
        second = MonthBudget(second_pool)

        reservation, error = second.reserve(0.1, "extract")

        self.assertIsNone(reservation)
        self.assertIn("could not be recorded", error)
        self.assertEqual(second.stopped_by, "database")

    def test_reconcile_counts_the_reserved_amount_and_releases_it(self):
        from enrichment.budget import reconcile_unresolved

        save_limits(self.pool, 0.0, 10.0)
        self.add_reservation(1.25, note="extract", unresolved=True)
        budget = self.budget()

        cleared, error = reconcile_unresolved(self.pool)

        self.assertIsNone(error)
        self.assertEqual(cleared, 1)
        self.assertEqual(self.held(), 0.0)
        self.assertEqual(self.spent(), 1.25)
        reservation, reserve_error = budget.reserve(0.5, "extract")
        self.assertIsNone(reserve_error)
        self.assertIsNotNone(reservation)

    def test_a_changed_limit_is_seen_at_the_next_reservation(self):
        save_limits(self.pool, 0.0, 100.0)
        budget = self.budget()
        reservation, error = budget.reserve(0.5, "extract")
        self.assertIsNone(error)
        budget.settle(reservation, recorded=True)

        save_limits(self.pool, 0.0, 0.4)
        refused, refused_error = budget.reserve(0.5, "extract")

        self.assertIsNone(refused)
        self.assertIn("stop amount", refused_error)

    def test_the_alert_warns_when_it_is_reached_exactly(self):
        save_limits(self.pool, 1.0, 10.0)
        self.add_tool_cost(1.0, self.month_start() + timedelta(seconds=1))
        budget = self.budget()

        with self.assertLogs(level="WARNING") as captured:
            reservation, error = budget.reserve(0.1, "extract")

        self.assertIsNone(error)
        self.assertIsNotNone(reservation)
        output = "\n".join(captured.output)
        self.assertIn("1.00", output)
        self.assertIn("alert", output)

    def test_a_database_error_stops_new_work(self):
        budget = MonthBudget(BrokenPool())

        reservation, error = budget.reserve(1.0, "extract")

        self.assertIsNone(reservation)
        self.assertTrue(error.startswith("db: "))
        self.assertEqual(budget.stopped_by, "database")

    def test_a_failed_step_write_leaves_the_reservation_unresolved(self):
        from enrichment.steps import StepRecorder, now_utc

        save_limits(self.pool, 0.0, 10.0)
        budget = self.budget()
        reservation, error = budget.reserve(1.0, "extract")
        self.assertIsNone(error)
        recorder = StepRecorder(self.pool, 999999, 999999, 1)

        with self.assertLogs(level="WARNING"):
            recorder.record("extract", "ok", now_utc(), 10, 1.0, "a step", reservation=reservation)

        self.assertTrue(recorder.last_failed)
        budget.settle(reservation, recorded=False)
        refused, refused_error = budget.reserve(0.1, "extract")
        self.assertIsNone(refused)
        self.assertIn("could not be recorded", refused_error)

    def test_a_failed_tool_cost_write_leaves_the_reservation_unresolved(self):
        save_limits(self.pool, 0.0, 10.0)
        budget = self.budget()
        reservation, error = budget.reserve(1.0, "matchmaker")
        self.assertIsNone(error)

        recorded, record_error = record_tool_cost(
            BrokenPool(), "matchmaker", 1.0, True, reservation=reservation,
        )

        self.assertIsNone(recorded)
        self.assertTrue(record_error.startswith("db: "))
        budget.settle(reservation, recorded=False)
        refused, refused_error = budget.reserve(0.1, "matchmaker")
        self.assertIsNone(refused)
        self.assertIn("could not be recorded", refused_error)


class TestCheckMonth(BudgetDatabaseTestCase):

    def test_over_the_alert_amount_warns_and_returns_the_state(self):
        from enrichment.budget import check_month

        save_limits(self.pool, 100.0, 200.0)
        self.add_tool_cost(150.0, self.month_start() + timedelta(seconds=1))

        with self.assertLogs(level="WARNING") as captured:
            state, error = check_month(self.pool)

        self.assertIsNone(error)
        self.assertEqual(state, {"spent": 150.0, "held": 0.0, "alert": 100.0, "stop": 200.0})
        output = "\n".join(captured.output)
        self.assertIn("100", output)
        self.assertIn("150", output)

    def test_the_alert_amount_warns_when_it_is_reached_exactly(self):
        from enrichment.budget import check_month

        save_limits(self.pool, 150.0, 200.0)
        self.add_tool_cost(150.0, self.month_start() + timedelta(seconds=1))

        with self.assertLogs(level="WARNING") as captured:
            state, error = check_month(self.pool)

        self.assertIsNone(error)
        self.assertEqual(state["spent"], 150.0)
        self.assertIn("150", "\n".join(captured.output))

    def test_check_month_marks_an_expired_hold_for_reconciliation(self):
        from enrichment.budget import check_month, unresolved_reservations

        self.add_reservation(0.9, expired=True)

        state, error = check_month(self.pool)

        self.assertIsNone(state)
        self.assertIn("could not be recorded", error)
        unresolved, read_error = unresolved_reservations(self.pool)
        self.assertIsNone(read_error)
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["amount"], 0.9)

    def test_a_read_only_check_does_not_expire_the_hold(self):
        from enrichment.budget import check_month

        self.add_reservation(0.9, expired=True)

        with self.assertLogs(level="WARNING") as captured:
            state, error = check_month(self.pool, expire_holds=False)

        self.assertIsNone(state)
        self.assertIn("expired", error)
        self.assertIn("expired", "\n".join(captured.output))
        with self.pool.connection() as conn:
            unresolved = conn.execute(
                "SELECT unresolved FROM spending_reservations ORDER BY id"
            ).fetchone()[0]
        self.assertFalse(unresolved)

        state, error = check_month(self.pool)
        self.assertIsNone(state)
        self.assertIn("could not be recorded", error)
        with self.pool.connection() as conn:
            unresolved = conn.execute(
                "SELECT unresolved FROM spending_reservations ORDER BY id"
            ).fetchone()[0]
        self.assertTrue(unresolved)

    def test_an_unresolved_reservation_refuses_the_start_check(self):
        from enrichment.budget import check_month

        self.add_reservation(0.5, unresolved=True)

        state, error = check_month(self.pool)

        self.assertIsNone(state)
        self.assertIn("could not be recorded", error)

    def test_held_money_counts_towards_the_stop_amount(self):
        from enrichment.budget import check_month

        save_limits(self.pool, 0.0, 2.0)
        self.add_reservation(2.0)

        state, error = check_month(self.pool)

        self.assertIsNone(state)
        self.assertIn("stop amount", error)

    def test_at_the_stop_amount_starts_nothing(self):
        from enrichment.budget import check_month

        save_limits(self.pool, 100.0, 200.0)
        self.add_tool_cost(200.0, self.month_start() + timedelta(seconds=1))

        state, error = check_month(self.pool)

        self.assertIsNone(state)
        self.assertEqual(
            error,
            "budget: this month's stop amount of $200.00 is reached ($200.00 spent or held), "
            "nothing was started",
        )

    def test_a_database_error_is_returned(self):
        from enrichment.budget import check_month

        state, error = check_month(BrokenPool())

        self.assertIsNone(state)
        self.assertTrue(error.startswith("db: "))


class TestCostGate(unittest.TestCase):

    def test_no_limit_is_reached_and_no_reason_is_set(self):
        gate = CostGate(1.0, FakeMonth())

        self.assertFalse(gate.reached(0.5))
        self.assertIsNone(gate.stopped_by)

    def test_max_cost_stop_is_named(self):
        gate = CostGate(0.01, FakeMonth())

        self.assertTrue(gate.reached(0.01))
        self.assertEqual(gate.stopped_by, "max_cost")

    def test_a_cached_job_is_not_refused_at_the_stop_amount(self):
        gate = CostGate(None, FakeMonth(stopped=False))

        self.assertFalse(gate.reached(0.0))
        self.assertIsNone(gate.stopped_by)

    def test_month_stop_is_named_month(self):
        gate = CostGate(None, FakeMonth(stopped=True, stopped_by="month"))

        self.assertTrue(gate.reached(0.0))
        self.assertEqual(gate.stopped_by, "month")

    def test_a_failed_month_write_is_named_database(self):
        gate = CostGate(None, FakeMonth(stopped=True, stopped_by="database"))

        self.assertTrue(gate.reached(0.0))
        self.assertEqual(gate.stopped_by, "database")

    def test_add_only_tracks_the_command_total(self):
        gate = CostGate(None, FakeMonth())

        gate.add(1.25)

        self.assertEqual(gate.total(), 1.25)


class TestLimitsCommand(BudgetDatabaseTestCase):

    def set_limits(self, alert: float, stop: float) -> None:
        saved, error = save_limits(self.pool, alert, stop)
        self.assertIsNone(error)
        self.assertTrue(saved)

    def test_shows_both_amounts_and_this_months_spending(self):
        from db_tool import run_limits

        self.set_limits(100.0, 200.0)
        self.add_tool_cost(3.5, self.month_start() + timedelta(seconds=1))

        with self.assertLogs(level="INFO") as captured:
            run_limits(self.pool, None, None)

        output = "\n".join(captured.output)
        self.assertIn("this month $3.50 spent", output)
        self.assertIn("alert $100.00", output)
        self.assertIn("stop $200.00", output)

    def test_one_amount_alone_is_refused(self):
        from db_tool import run_limits

        for alert, stop in ((100.0, None), (None, 200.0)):
            with self.subTest(alert=alert, stop=stop), self.assertLogs(level="ERROR") as captured, \
                    self.assertRaises(SystemExit) as raised:
                run_limits(self.pool, alert, stop)
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("give both", "\n".join(captured.output))

        self.assertEqual(self.limits(), DEFAULTS)

    def test_setting_prints_the_old_and_new_amounts(self):
        from db_tool import run_limits

        self.set_limits(100.0, 200.0)

        with self.assertLogs(level="INFO") as captured:
            run_limits(self.pool, 150.0, 250.0)

        output = "\n".join(captured.output)
        self.assertIn("alert $100.00 -> $150.00", output)
        self.assertIn("stop $200.00 -> $250.00", output)
        self.assertEqual(self.limits(), {"alert": 150.0, "stop": 250.0})

    def test_an_unresolved_reservation_is_shown(self):
        from db_tool import run_limits

        self.add_reservation(1.5, note="extract", unresolved=True)

        with self.assertLogs(level="WARNING") as captured:
            run_limits(self.pool, None, None)

        self.assertIn("unresolved reservation", "\n".join(captured.output))

    def test_clear_unresolved_counts_the_amount_and_releases_it(self):
        from db_tool import run_limits

        self.add_reservation(1.5, note="extract", unresolved=True)

        with self.assertLogs(level="INFO") as captured:
            run_limits(self.pool, None, None, clear_unresolved=True)

        self.assertIn("1 unresolved reservations counted as spent", "\n".join(captured.output))
        self.assertEqual(self.held(), 0.0)
        self.assertEqual(self.spent(), 1.5)


if __name__ == "__main__":
    unittest.main()
