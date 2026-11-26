import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.run_lock import RUN_LOCK_CLASS_ID, acquire_run_lock, release_run_lock

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

VIEWS = ["v_runs", "v_jobs", "v_steps", "v_job_experts"]

# The views that never name an attorney column. v_job_experts has a count column called
# "attorneys", which is a number and not a name, an email, a phone or an address.
ATTR_DATA_VIEWS = ["v_runs", "v_jobs", "v_steps"]

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_DASHBOARD = REPO_ROOT / "grafana" / "dashboards" / "run.json"
SCHEMA_FILE = REPO_ROOT / "enrichment" / "schema.sql"

FORBIDDEN_COLUMN_PARTS = ["attorney", "email", "phone", "address", "first_name", "last_name"]

# Made-up attorney data, never a real person or firm.
ATTORNEY_FIRST_NAME = "Zelda"
ATTORNEY_LAST_NAME = "Marchetti"
ATTORNEY_EMAIL = "zelda.marchetti@example-firm.test"
ATTORNEY_PHONE = "+1 555 010 0911"
ATTORNEY_ADDRESS = "88 Fictional Avenue, Testville"


def output_row(**values) -> dict:
    """One flat output row with the base columns the views read."""

    row = {
        "row_index": 2,
        "expert": "expert",
        "pdf_url": "https://example.test/complaint.pdf",
        "pdf_downloaded": "TRUE",
        "download_error": "",
        "extract_error": "",
        "extract_warning": "",
        "ocr_used": "FALSE",
        "case_name_short": "",
        "expert_fit": "",
        "confidence_score": "",
        "nature_of_suit": "",
    }
    row.update(values)
    return row


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class ViewTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def tearDown(self):
        self.pool.close()

    def add_run(self, expert: str = "expert", status: str = "running", settings: dict | None = None,
                created_at: datetime | None = None, finished_at: datetime | None = None) -> int:
        created = created_at if created_at is not None else datetime.now(UTC) - timedelta(minutes=2)
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, settings, status, "
                "created_at, finished_at) VALUES ('sheet', 'Input', 'Output', %s, %s, %s, %s, %s) "
                "RETURNING id",
                (expert, Jsonb(settings) if settings is not None else None, status, created, finished_at),
            ).fetchone()
        return row[0]

    def add_job(self, run_id: int, row_index: int, status: str = "queued",
                output_rows: list[dict] | None = None, error: str | None = None, cost: float = 0.0,
                attempts: int = 0, started_at: datetime | None = None,
                finished_at: datetime | None = None,
                complaint_link: str = "https://example.test/complaint.pdf") -> int:
        input_row = {"row_index": row_index, "Complaint Link": complaint_link}
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row, status, output_rows, cost, error, "
                "started_at, finished_at, attempts) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (run_id, row_index, Jsonb(input_row), status,
                 Jsonb(output_rows) if output_rows is not None else None, cost, error,
                 started_at, finished_at, attempts),
            ).fetchone()
        return row[0]

    def add_step(self, run_id: int, job_id: int, step: str = "download", status: str = "ok",
                 cost: float = 0.0, detail: str = "", attempt: int = 1,
                 started_at: datetime | None = None, duration_ms: int = 100) -> None:
        started = started_at if started_at is not None else datetime.now(UTC) - timedelta(minutes=1)
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, cost, detail) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (run_id, job_id, attempt, step, status, started, duration_ms, cost, detail),
            )

    def run_row(self, run_id: int) -> dict:
        with self.pool.connection() as conn:
            cursor = conn.execute("SELECT * FROM v_runs WHERE run_id = %s", (run_id,))
            row = cursor.fetchone()
            columns = [description.name for description in cursor.description]
        return dict(zip(columns, row))


class TestRunView(ViewTestCase):

    def test_run_counts_match_the_jobs(self):
        run_id = self.add_run(settings={"board": {"expert_label": "Label A", "row_index": 7}})
        self.add_job(run_id, 2, status="queued")
        working_id = self.add_job(run_id, 3, status="working",
                                  started_at=datetime.now(UTC) - timedelta(minutes=1))
        self.add_step(run_id, working_id, "download", "ok", 0.04)
        self.add_job(run_id, 4, status="done", cost=0.30, output_rows=[output_row()])
        self.add_job(run_id, 5, status="done", cost=0.10, error="extract: boom",
                     output_rows=[output_row(download_error="", extract_error="extract: boom")])

        row = self.run_row(run_id)

        self.assertEqual(row["expert"], "expert")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["board_label"], "Label A")
        self.assertEqual(row["board_row"], 7)
        self.assertEqual(row["jobs_total"], 4)
        self.assertEqual(row["jobs_done"], 1)
        self.assertEqual(row["jobs_working"], 1)
        self.assertEqual(row["jobs_queued"], 1)
        self.assertEqual(row["jobs_failed"], 1)
        self.assertEqual(row["jobs_cost"], Decimal("0.40"))
        self.assertEqual(row["percent_done"], Decimal("50.0"))
        self.assertEqual(row["rows_per_minute"], Decimal("1.0"))

    def test_run_cost_counts_steps_of_killed_rows(self):
        run_id = self.add_run()
        job_id = self.add_job(run_id, 2, status="working", cost=0.0,
                              started_at=datetime.now(UTC) - timedelta(minutes=1))
        self.add_step(run_id, job_id, "ocr", "ok", 0.25)

        row = self.run_row(run_id)

        self.assertEqual(row["jobs_cost"], Decimal(0))
        self.assertEqual(row["steps_cost"], Decimal("0.25"))
        self.assertEqual(row["jobs_done"], 0)
        self.assertEqual(row["jobs_working"], 1)

    def test_run_without_jobs_does_not_divide_by_zero(self):
        created = datetime.now(UTC)
        empty_run = self.add_run(created_at=created, status="finished", finished_at=created)
        done_run = self.add_run(created_at=created, status="finished", finished_at=created)
        self.add_job(done_run, 2, status="done", cost=0.1, output_rows=[output_row()])

        empty = self.run_row(empty_run)
        done = self.run_row(done_run)

        self.assertEqual(empty["jobs_total"], 0)
        self.assertEqual(empty["percent_done"], 0)
        self.assertEqual(empty["rows_per_minute"], 0)
        self.assertIsNone(done["rows_per_minute"])

    def test_run_and_job_views_agree_on_failures_for_old_and_new_runs(self):
        new_run = self.add_run()
        self.add_job(new_run, 2, status="done", error="extract: boom",
                     output_rows=[output_row()])
        self.add_job(new_run, 3, status="done", output_rows=[output_row()])
        old_run = self.add_run()
        self.add_job(old_run, 2, status="done",
                     output_rows=[output_row(download_error="download: 404 not found")])
        self.add_job(old_run, 3, status="done",
                     output_rows=[output_row(extract_error="extract: no reply")])

        run_ids = [new_run, old_run]
        with self.pool.connection() as conn:
            runs = {row[0]: row[1:] for row in conn.execute(
                "SELECT run_id, jobs_total, jobs_done, jobs_failed FROM v_runs "
                "WHERE run_id = ANY(%s)", (run_ids,)
            ).fetchall()}
            jobs = {row[0]: row[1:] for row in conn.execute(
                "SELECT run_id, "
                "count(*) FILTER (WHERE status = 'failed'), "
                "count(*) FILTER (WHERE status = 'done'), "
                "count(*) "
                "FROM v_jobs WHERE run_id = ANY(%s) GROUP BY run_id", (run_ids,)
            ).fetchall()}

        for run_id in run_ids:
            total, done, failed = runs[run_id]
            self.assertEqual(failed, jobs[run_id][0])
            self.assertEqual(done, jobs[run_id][1])
            self.assertEqual(total, jobs[run_id][2])
        self.assertEqual(runs[new_run][2], 1)
        self.assertEqual(runs[old_run][2], 2)

    def test_run_holding_its_lock_is_live_and_running(self):
        run_id = self.add_run()
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        row = self.run_row(run_id)

        self.assertTrue(row["live"])
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["state"], "running")

    def test_run_without_its_lock_is_interrupted(self):
        run_id = self.add_run()

        row = self.run_row(run_id)

        self.assertFalse(row["live"])
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["state"], "interrupted")

    def test_resumed_run_is_running_while_it_holds_its_lock(self):
        # --resume continues a run that stopped at its cost limit; its status says stopped until the end
        run_id = self.add_run(status="stopped", finished_at=datetime.now(UTC) - timedelta(minutes=1))
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        self.assertEqual(self.run_row(run_id)["state"], "running")

    def test_stopped_run_without_its_lock_stays_stopped(self):
        run_id = self.add_run(status="stopped", finished_at=datetime.now(UTC))

        self.assertEqual(self.run_row(run_id)["state"], "stopped")

    def test_finished_run_that_is_exported_again_stays_finished(self):
        run_id = self.add_run(status="finished", finished_at=datetime.now(UTC))
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        self.assertEqual(self.run_row(run_id)["state"], "finished")

    def test_finished_run_is_never_interrupted(self):
        run_id = self.add_run(status="finished", finished_at=datetime.now(UTC))

        row = self.run_row(run_id)

        self.assertFalse(row["live"])
        self.assertEqual(row["state"], "finished")

    def test_lock_class_id_in_the_schema_is_the_one_in_run_lock(self):
        run_id = self.add_run()
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        with self.pool.connection() as conn:
            class_id = conn.execute(
                "SELECT classid::bigint FROM pg_locks "
                "WHERE locktype = 'advisory' AND objid::bigint = %s "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND granted",
                (run_id,),
            ).fetchone()[0]
        schema_text = SCHEMA_FILE.read_text(encoding="utf-8")

        self.assertEqual(class_id, RUN_LOCK_CLASS_ID)
        self.assertIn(f"classid::bigint = {RUN_LOCK_CLASS_ID}", schema_text)


class TestJobView(ViewTestCase):

    def test_job_shows_first_output_row_only(self):
        run_id = self.add_run(created_at=datetime.now(UTC) - timedelta(minutes=1))
        self.add_job(
            run_id, 2, status="done",
            output_rows=[
                output_row(case_name_short="First case", expert_fit="strong_fit"),
                output_row(case_name_short="Second case", expert_fit="not_fit"),
            ],
            started_at=datetime.now(UTC) - timedelta(seconds=30),
            finished_at=datetime.now(UTC),
        )

        with self.pool.connection() as conn:
            cursor = conn.execute("SELECT * FROM v_jobs WHERE run_id = %s", (run_id,))
            rows = cursor.fetchall()
            columns = [description.name for description in cursor.description]

        self.assertEqual(len(rows), 1)
        job = dict(zip(columns, rows[0]))
        self.assertEqual(job["case_name_short"], "First case")
        self.assertEqual(job["expert_fit"], "strong_fit")
        self.assertEqual(job["row_index"], 2)
        self.assertEqual(job["expert"], "expert")
        self.assertEqual(job["complaint_link"], "https://example.test/complaint.pdf")

    def test_failed_row_has_status_failed(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="done", output_rows=[output_row()])
        self.add_job(run_id, 3, status="done", error="extract: boom",
                     output_rows=[output_row()])

        with self.pool.connection() as conn:
            statuses = dict(conn.execute(
                "SELECT row_index, status FROM v_jobs WHERE run_id = %s", (run_id,)
            ).fetchall())

        self.assertEqual(statuses[2], "done")
        self.assertEqual(statuses[3], "failed")

    def test_status_is_the_job_status_for_other_rows(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="queued")
        self.add_job(run_id, 3, status="working",
                     started_at=datetime.now(UTC) - timedelta(seconds=10))
        self.add_job(run_id, 4, status="done", output_rows=[output_row()])

        with self.pool.connection() as conn:
            statuses = dict(conn.execute(
                "SELECT row_index, status FROM v_jobs WHERE run_id = %s", (run_id,)
            ).fetchall())

        self.assertEqual(statuses[2], "queued")
        self.assertEqual(statuses[3], "working")
        self.assertEqual(statuses[4], "done")

    def test_working_rows_of_an_interrupted_run_are_not_in_progress(self):
        interrupted = self.add_run()
        self.add_job(interrupted, 2, status="working",
                     started_at=datetime.now(UTC) - timedelta(seconds=10))
        live = self.add_run()
        self.add_job(live, 2, status="working",
                     started_at=datetime.now(UTC) - timedelta(seconds=10))
        lock, error = acquire_run_lock(TEST_DATABASE_URL, live)
        self.assertIsNone(error)
        self.addCleanup(release_run_lock, lock)

        with self.pool.connection() as conn:
            progress = dict(conn.execute(
                "SELECT run_id, in_progress FROM v_jobs WHERE run_id = ANY(%s)",
                ([interrupted, live],),
            ).fetchall())

        self.assertFalse(progress[interrupted])
        self.assertTrue(progress[live])

    def test_status_filter_values_all_occur_in_the_result_rule(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="queued")
        self.add_job(run_id, 3, status="working",
                     started_at=datetime.now(UTC) - timedelta(seconds=10))
        self.add_job(run_id, 4, status="done", output_rows=[output_row()])
        self.add_job(run_id, 5, status="done", error="extract: boom",
                     output_rows=[output_row()])

        with self.pool.connection() as conn:
            statuses = {row[0] for row in conn.execute(
                "SELECT DISTINCT status FROM v_jobs WHERE run_id = %s", (run_id,)
            ).fetchall()}
        dashboard = json.loads(RUN_DASHBOARD.read_text(encoding="utf-8"))
        status_variable = next(
            variable for variable in dashboard["templating"]["list"]
            if variable["name"] == "status")
        options = set(status_variable["query"].split(",")) - {"all"}

        self.assertEqual(statuses, options)

    def test_suffixed_case_name_is_shown(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="done", output_rows=[
            output_row(case_name_short="", case_name_short_construction="Suffixed case"),
        ])

        with self.pool.connection() as conn:
            row = conn.execute("SELECT case_name_short FROM v_jobs WHERE run_id = %s",
                               (run_id,)).fetchone()

        self.assertEqual(row[0], "Suffixed case")

    def test_failed_row_shows_its_error(self):
        run_id = self.add_run()
        output_failure = self.add_job(
            run_id, 2, status="done",
            output_rows=[output_row(download_error="download: 404 not found")],
        )
        job_failure = self.add_job(
            run_id, 3, status="done", error="extract: no reply",
            output_rows=[output_row()],
        )

        with self.pool.connection() as conn:
            errors = dict(conn.execute(
                "SELECT row_index, error FROM v_jobs WHERE run_id = %s", (run_id,)
            ).fetchall())

        self.assertEqual(errors[2], "download: 404 not found")
        self.assertEqual(errors[3], "extract: no reply")
        self.assertIsNotNone(output_failure)
        self.assertIsNotNone(job_failure)


class TestViewSafety(ViewTestCase):

    def view_columns(self) -> dict[str, list[str]]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = ANY(%s) "
                "ORDER BY table_name, ordinal_position",
                (VIEWS,),
            ).fetchall()
        columns = {view: [] for view in VIEWS}
        for view, column in rows:
            columns[view].append(column)
        return columns

    def test_no_view_column_is_named_like_attorney_data(self):
        columns = self.view_columns()

        for view in ATTR_DATA_VIEWS:
            self.assertTrue(columns[view], f"{view} has no columns")
            for column in columns[view]:
                for part in FORBIDDEN_COLUMN_PARTS:
                    self.assertNotIn(part, column.lower(), f"{view}.{column} names attorney data")

    def test_v_job_experts_has_the_named_columns(self):
        columns = self.view_columns()

        self.assertEqual(columns["v_job_experts"], [
            "run_id", "job_id", "row_index", "expert", "match_rank", "match_percent",
            "expert_fit", "error", "attorneys",
        ])

    def test_v_steps_has_the_new_columns_at_the_end(self):
        columns = self.view_columns()

        self.assertEqual(columns["v_steps"][-4:],
                         ["provider", "tokens_in", "tokens_out", "tokens_reasoning"])

    def test_no_view_value_holds_attorney_data(self):
        run_id = self.add_run()
        job_id = self.add_job(
            run_id, 2, status="done", error=f"lookup: wrote to {ATTORNEY_EMAIL}",
            output_rows=[output_row(
                case_name_short="Fixture case",
                attorney_first_name=ATTORNEY_FIRST_NAME,
                attorney_last_name=ATTORNEY_LAST_NAME,
                attorney_email=ATTORNEY_EMAIL,
                attorney_phone=ATTORNEY_PHONE,
                attorney_address=ATTORNEY_ADDRESS,
            )],
        )
        self.add_step(run_id, job_id, "email_lookup", "ok", 0.01,
                      f"wrote to {ATTORNEY_EMAIL}")

        with self.pool.connection() as conn:
            stored = conn.execute("SELECT output_rows FROM jobs WHERE id = %s", (job_id,)).fetchone()[0]
            values = []
            for view in VIEWS:
                for row in conn.execute(f"SELECT * FROM {view}").fetchall():
                    for value in row:
                        values.append(str(value))

        self.assertIn(ATTORNEY_EMAIL, str(stored))
        joined = "\n".join(values)
        for secret in (ATTORNEY_FIRST_NAME, ATTORNEY_LAST_NAME, ATTORNEY_EMAIL,
                       ATTORNEY_PHONE, ATTORNEY_ADDRESS):
            self.assertNotIn(secret, joined, f"{secret!r} is visible in a view")
        self.assertIn("<email>", joined)


class TestJobExpertView(ViewTestCase):
    """One row per job and expert, from the output rows of every run."""

    def view_rows(self, run_id: int) -> list[dict]:
        with self.pool.connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM v_job_experts WHERE run_id = %s ORDER BY expert", (run_id,)
            )
            rows = cursor.fetchall()
            columns = [description.name for description in cursor.description]
        return [dict(zip(columns, row)) for row in rows]

    def match_row(self, expert: str, rank, **values) -> dict:
        return output_row(expert=expert, match_rank=rank, match_percent="92",
                          matched_experts=f"{expert} 92", reader_summary="a summary", **values)

    def test_v_job_experts_has_one_row_per_job_and_expert(self):
        run_id = self.add_run()
        job_id = self.add_job(run_id, 2, status="done", output_rows=[
            self.match_row("expert-a", "1"),
            self.match_row("expert-a", "1"),
            self.match_row("expert-b", "2"),
        ])

        rows = self.view_rows(run_id)

        self.assertEqual([row["expert"] for row in rows], ["expert-a", "expert-b"])
        self.assertEqual([row["attorneys"] for row in rows], [2, 1])
        self.assertEqual(rows[0]["job_id"], job_id)
        self.assertEqual(rows[0]["match_rank"], "1")
        self.assertEqual(rows[0]["match_percent"], Decimal(92))

    def test_error_of_one_expert_is_not_shown_for_the_others(self):
        run_id = self.add_run()
        job_id = self.add_job(run_id, 2, status="done", output_rows=[
            self.match_row("expert-a", "1"),
            self.match_row("expert-b", "2", extract_error="validate: expert_fit is missing"),
        ])
        with self.pool.connection() as conn:
            conn.execute("UPDATE jobs SET error = 'validate: expert_fit is missing' WHERE id = %s", (job_id,))

        rows = self.view_rows(run_id)

        self.assertEqual([(row["expert"], row["error"]) for row in rows],
                         [("expert-a", None), ("expert-b", "validate: expert_fit is missing")])

    def test_v_job_experts_of_a_normal_run(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="done", output_rows=[
            output_row(expert="expert-a", expert_fit="strong_fit"),
            output_row(expert="expert-a", expert_fit="strong_fit"),
        ])

        rows = self.view_rows(run_id)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expert"], "expert-a")
        self.assertEqual(rows[0]["expert_fit"], "strong_fit")
        self.assertIsNone(rows[0]["match_rank"])
        self.assertIsNone(rows[0]["match_percent"])
        self.assertEqual(rows[0]["attorneys"], 2)

    def test_v_job_experts_holds_no_attorney_data(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="done", output_rows=[output_row(
            expert="expert-a",
            attorney_first_name=ATTORNEY_FIRST_NAME,
            attorney_last_name=ATTORNEY_LAST_NAME,
            attorney_email=ATTORNEY_EMAIL,
            attorney_phone=ATTORNEY_PHONE,
            attorney_address=ATTORNEY_ADDRESS,
            extract_error=f"lookup: wrote to {ATTORNEY_EMAIL}",
        )])

        rows = self.view_rows(run_id)

        joined = json.dumps(rows)
        for secret in (ATTORNEY_FIRST_NAME, ATTORNEY_LAST_NAME, ATTORNEY_EMAIL,
                       ATTORNEY_PHONE, ATTORNEY_ADDRESS):
            self.assertNotIn(secret, joined)
        self.assertIn("<email>", rows[0]["error"])

    def test_v_job_experts_keeps_reading_rows_with_no_expert_apart(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, status="done", output_rows=[
            output_row(expert="", match_rank="none", match_percent="20"),
            output_row(expert="", match_rank="none", match_percent="20"),
        ])

        rows = self.view_rows(run_id)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expert"], "")
        self.assertEqual(rows[0]["attorneys"], 2)


if __name__ == "__main__":
    unittest.main()
