import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

import db_tool
from enrichment import retention
from enrichment.board_runner import resume_board_run
from enrichment.db import apply_schema
from enrichment.export import export_run, save_csv
from enrichment.job_queue import get_run
from enrichment.pipeline import (
    cleared_run_error,
    plan_rows,
    resume_details,
    resume_run,
    retry_plan,
)
from enrichment.retention import (
    acquire_purge_lock,
    clear_old_runs,
    clear_run_job_batch,
    db_message,
    delete_saved_answers,
    mark_run_cleared,
    purge,
    purge_csv_files,
    purge_cutoff,
    release_purge_lock,
)
from enrichment.run_lock import acquire_run_lock, release_run_lock

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 4
LINK = "Complaint Link"
MARKER = "ZzPrivateMarkerZz"
OUTPUT_DIR = "output"

DROP_TABLES = (
    "DROP TABLE IF EXISTS screenings, spending_reservations, spending_limits, "
    "tool_costs, job_steps, jobs, runs, reading_lookups, readings, "
    "match_checks, matches, ocr_texts, extracts, smartlead_emails, smartlead_leads, "
    "smartlead_progress, smartlead_campaigns, smartlead_categories CASCADE"
)

SAVED_ANSWER_TABLES = ("extracts", "ocr_texts", "readings", "reading_lookups", "matches", "match_checks",
                       "screenings")

SEARCHED_TABLES = SAVED_ANSWER_TABLES + ("jobs",)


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


class FakeService:
    """Records sheet writes. A cleared run must never reach it."""

    def __init__(self):
        self.calls = []

    def spreadsheets(self):
        return self


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class RetentionTestCase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.cutoff, error = purge_cutoff(self.pool)
        self.assertIsNone(error)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        self.pool.close()

    def add_extract(self, url: str, created_at: datetime, used_at: datetime | None = None,
                    expert: str = "expert", extract: dict | None = None) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO extracts (expert, url, prompt_version, source, cost, email_lookup, "
                "extract, created_at, used_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (expert, url, "v1", "native", 0.1, True,
                 Jsonb(extract if extract is not None else {"attorneys": []}),
                 created_at, used_at if used_at is not None else created_at),
            )

    def add_ocr_text(self, url: str, created_at: datetime, used_at: datetime | None = None) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ocr_texts (url, text, cost, created_at, used_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (url, "ocr body", 0.2, created_at, used_at if used_at is not None else created_at),
            )

    def add_reading(self, url: str, created_at: datetime, version: str = "v1") -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO readings (url, version, reading, cost, created_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (url, version, Jsonb({"summary": "a reading"}), 0.1, created_at),
            )

    def add_reading_lookup(self, url: str, created_at: datetime) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO reading_lookups (url, first_name, last_name, search_query, email, "
                "email_source, email_check, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (url, "First", "Last", "find First Last", "first@example.test", "lookup",
                 "no firm to compare", created_at),
            )

    def add_screening(self, url: str, created_at: datetime) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO screenings (category, radar_link, version, status, input_row, raw_reply, created_at) "
                "VALUES ('category', %s, 'v1', 'held', %s, 'raw', %s)",
                (url, Jsonb({"Case Name": "a case"}), created_at),
            )

    def add_match(self, url: str, created_at: datetime, version: str = "v1") -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO matches (url, version, matches, dropped, cost, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (url, version, Jsonb([{"expert": "expert", "percent": 90}]), Jsonb([]), 0.1, created_at),
            )

    def add_check(self, url: str, created_at: datetime, version: str = "v1",
                  band: str = "strong") -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO match_checks (url, expert, version, seed, band, p0, p1, p2, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (url, "expert", version, 1, band, 0.1, 0.2, 0.3, created_at),
            )

    def add_one_of_each(self, created_at: datetime, tag: str) -> None:
        self.add_extract(f"https://example.test/{tag}.pdf", created_at, expert=f"expert_{tag}")
        self.add_ocr_text(f"https://example.test/ocr_{tag}.pdf", created_at)
        self.add_reading(f"https://example.test/reading_{tag}.pdf", created_at)
        self.add_reading_lookup(f"https://example.test/lookup_{tag}.pdf", created_at)
        self.add_match(f"https://example.test/match_{tag}.pdf", created_at)
        self.add_screening(f"https://example.test/screening_{tag}", created_at)
        self.add_check(f"https://example.test/check_{tag}.pdf", created_at)

    def table_count(self, table: str) -> int:
        with self.pool.connection() as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def set_cleared(self, run_id: int) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET cleared_at = now() WHERE id = %s", (run_id,))

    def add_run(self, created_at: datetime, expert: str = "expert", status: str = "finished",
                settings: dict | None = None) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, settings, status, "
                "created_at, finished_at) VALUES ('sheet', 'Input', 'Output', %s, %s, %s, %s, %s) "
                "RETURNING id",
                (expert, Jsonb(settings) if settings is not None else None, status, created_at,
                 created_at + timedelta(hours=1)),
            ).fetchone()
        return row[0]

    def add_job(self, run_id: int, row_index: int, status: str = "done",
                output_rows: list[dict] | None = None, error: str | None = None,
                cost: float = 0.5, attempts: int = 1,
                input_row: dict | None = None) -> int:
        if input_row is None:
            input_row = {"row_index": row_index, LINK: f"https://example.test/{row_index}.pdf",
                         "Complaint Link Copy": f"https://example.test/{row_index}.pdf",
                         "Plaintiff Name": f"Person {row_index}"}
        started = datetime.now(UTC) - timedelta(days=2)
        finished = started + timedelta(minutes=1) if status == "done" else None
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row, status, output_rows, cost, error, "
                "started_at, finished_at, attempts) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (run_id, row_index, Jsonb(input_row), status,
                 Jsonb(output_rows) if output_rows is not None else None, cost, error,
                 started, finished, attempts),
            ).fetchone()
        return row[0]

    def job_row(self, job_id: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT output_rows, input_row, error, cleared, cost, status, attempts, "
                "started_at, finished_at FROM jobs WHERE id = %s", (job_id,),
            ).fetchone()
        return {
            "output_rows": row[0], "input_row": row[1], "error": row[2], "cleared": row[3],
            "cost": row[4], "status": row[5], "attempts": row[6], "started_at": row[7],
            "finished_at": row[8],
        }

    def run_row(self, run_id: int) -> dict:
        run, error = get_run(self.pool, run_id)
        self.assertIsNone(error)
        with self.pool.connection() as conn:
            created_at, finished_at = conn.execute(
                "SELECT created_at, finished_at FROM runs WHERE id = %s", (run_id,)
            ).fetchone()
        return {**run, "created_at": created_at, "finished_at": finished_at}


class TestRetentionSchema(RetentionTestCase):

    def test_schema_twice_on_a_database_with_rows_keeps_them_and_adds_retention_columns(self):
        run_id = self.add_run(datetime.now(UTC) - timedelta(days=200))
        job_id = self.add_job(run_id, 2, output_rows=[output_row()])
        self.add_extract("https://example.test/schema.pdf", datetime.now(UTC) - timedelta(days=200))

        applied, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(applied)
        self.assertEqual(self.run_row(run_id)["status"], "finished")
        self.assertEqual(self.job_row(job_id)["output_rows"], [output_row()])
        self.assertEqual(self.table_count("extracts"), 1)
        with self.pool.connection() as conn:
            run_columns = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'runs' ORDER BY ordinal_position"
            ).fetchall()
            job_columns = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'jobs' ORDER BY ordinal_position"
            ).fetchall()
        self.assertIn("cleared_at", [row[0] for row in run_columns])
        self.assertIn("cleared", [row[0] for row in job_columns])

    def test_a_new_run_has_no_cleared_at(self):
        run_id = self.add_run(datetime.now(UTC))

        self.assertIsNone(self.run_row(run_id)["cleared_at"])


class TestPurgeOldAnswers(RetentionTestCase):

    def test_row_just_under_the_cutoff_is_kept(self):
        self.add_one_of_each(self.cutoff + timedelta(minutes=1), "under")

        counts, error = delete_saved_answers(self.pool, self.cutoff)

        self.assertIsNone(error)
        for table in SAVED_ANSWER_TABLES:
            with self.subTest(table=table):
                self.assertEqual(counts[table], 0)
                self.assertEqual(self.table_count(table), 1)

    def test_row_exactly_at_the_cutoff_is_kept(self):
        self.add_one_of_each(self.cutoff, "exact")

        counts, error = delete_saved_answers(self.pool, self.cutoff)

        self.assertIsNone(error)
        for table in SAVED_ANSWER_TABLES:
            with self.subTest(table=table):
                self.assertEqual(counts[table], 0)
                self.assertEqual(self.table_count(table), 1)

    def test_row_older_than_the_cutoff_is_deleted(self):
        self.add_one_of_each(self.cutoff - timedelta(seconds=1), "over")

        counts, error = delete_saved_answers(self.pool, self.cutoff)

        self.assertIsNone(error)
        for table in SAVED_ANSWER_TABLES:
            with self.subTest(table=table):
                self.assertEqual(counts[table], 1)
                self.assertEqual(self.table_count(table), 0)

    def test_a_row_created_long_ago_but_used_yesterday_is_deleted(self):
        old = self.cutoff - timedelta(days=10)
        used = datetime.now(UTC) - timedelta(days=1)
        self.add_extract("https://example.test/used-extract.pdf", old, used_at=used)
        self.add_ocr_text("https://example.test/used-ocr.pdf", old, used_at=used)

        counts, error = delete_saved_answers(self.pool, self.cutoff)

        self.assertIsNone(error)
        self.assertEqual(counts["extracts"], 1)
        self.assertEqual(counts["ocr_texts"], 1)
        self.assertEqual(self.table_count("extracts"), 0)
        self.assertEqual(self.table_count("ocr_texts"), 0)

    def test_dry_run_counts_but_changes_nothing(self):
        self.add_one_of_each(self.cutoff - timedelta(days=1), "old")
        self.add_one_of_each(self.cutoff + timedelta(days=1), "new")
        before = {table: self.table_count(table) for table in SAVED_ANSWER_TABLES}

        counts, error = delete_saved_answers(self.pool, self.cutoff, dry_run=True)

        self.assertIsNone(error)
        for table in SAVED_ANSWER_TABLES:
            with self.subTest(table=table):
                self.assertEqual(counts[table], 1)
                self.assertEqual(self.table_count(table), before[table])
                self.assertEqual(before[table], 2)

    def test_every_old_row_is_deleted_when_the_batches_are_small(self):
        for number in range(5):
            self.add_extract(f"https://example.test/batch-{number}.pdf",
                             self.cutoff - timedelta(days=1), expert=f"expert_{number}")

        counts, error = delete_saved_answers(self.pool, self.cutoff, batch_rows=2)

        self.assertIsNone(error)
        self.assertEqual(counts["extracts"], 5)
        self.assertEqual(self.table_count("extracts"), 0)

    def test_a_database_error_in_one_table_is_reported_and_the_other_tables_still_run(self):
        self.add_one_of_each(self.cutoff - timedelta(days=1), "old")
        with self.pool.connection() as conn:
            conn.execute("DROP TABLE match_checks")

        counts, error = delete_saved_answers(self.pool, self.cutoff)

        self.assertEqual(counts["extracts"], 1)
        self.assertEqual(counts["matches"], 1)
        self.assertEqual(self.table_count("extracts"), 0)
        self.assertIsNotNone(error)
        self.assertIn("match_checks", error)
        self.assertTrue(error.startswith("db:"))


class TestClearOldRuns(RetentionTestCase):

    def test_every_kind_of_job_loses_its_content_and_keeps_its_numbers(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        good = self.add_job(run_id, 2, output_rows=[output_row(case_name_short="Smith v Jones")])
        failed = self.add_job(
            run_id, 3, output_rows=[output_row(download_error="download: 404 at https://example.test/3.pdf")],
            error="download: 404 at https://example.test/3.pdf",
        )
        crashed = self.add_job(run_id, 4, output_rows=None, error="worker: row failed")
        queued = self.add_job(run_id, 5, status="queued", output_rows=None, error=None, cost=0.0,
                              attempts=0)
        working = self.add_job(run_id, 6, status="working", output_rows=None, error=None, cost=0.0)

        dropped, error = clear_old_runs(self.pool, self.cutoff)

        self.assertIsNone(error)
        self.assertEqual(dropped["runs"], 1)
        self.assertEqual(dropped["jobs"], 5)
        for job_id in (good, failed, crashed, queued, working):
            with self.subTest(job=job_id):
                job = self.job_row(job_id)
                self.assertIsNone(job["output_rows"])
                self.assertIsNotNone(job["cleared"])
                self.assertEqual(set(job["input_row"]), {"row_index", LINK})
        self.assertEqual(self.job_row(good)["cleared"], [{"expert": "expert", "error": ""}])
        self.assertEqual(self.job_row(failed)["error"], "download")
        self.assertEqual(self.job_row(crashed)["error"], "worker")
        self.assertEqual(self.job_row(good)["cost"], 0.5)
        self.assertEqual(self.job_row(good)["status"], "done")
        self.assertEqual(self.job_row(good)["attempts"], 1)
        self.assertIsNotNone(self.job_row(working)["started_at"])
        self.assertEqual(self.job_row(queued)["status"], "queued")
        self.assertIsNotNone(self.run_row(run_id)["cleared_at"])

    def test_a_new_run_and_its_jobs_are_left_alone(self):
        old_run = self.add_run(self.cutoff - timedelta(minutes=1))
        new_run = self.add_run(self.cutoff + timedelta(minutes=1))
        old_job = self.add_job(old_run, 2, output_rows=[output_row()])
        new_job = self.add_job(new_run, 2, output_rows=[output_row()])

        clear_old_runs(self.pool, self.cutoff)

        self.assertIsNone(self.job_row(old_job)["output_rows"])
        self.assertEqual(self.job_row(new_job)["output_rows"], [output_row()])
        self.assertIsNone(self.run_row(new_run)["cleared_at"])

    def test_the_run_row_keeps_every_field_but_cleared_at(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1), settings={"workers": 2})
        before = self.run_row(run_id)

        clear_old_runs(self.pool, self.cutoff)

        after = self.run_row(run_id)
        for field in ("id", "sheet_id", "input_tab", "output_tab", "expert", "settings", "status",
                      "created_at", "finished_at"):
            with self.subTest(field=field):
                self.assertEqual(after[field], before[field])
        self.assertIsNotNone(after["cleared_at"])

    def test_dry_run_counts_the_run_and_its_jobs_and_changes_nothing(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        job_id = self.add_job(run_id, 2, output_rows=[output_row()])

        counts, error = clear_old_runs(self.pool, self.cutoff, dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)
        self.assertEqual(counts["jobs"], 1)
        self.assertIsNone(self.run_row(run_id)["cleared_at"])
        self.assertEqual(self.job_row(job_id)["output_rows"], [output_row()])

    def test_a_live_old_run_is_left_alone_and_the_next_purge_clears_it(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        job_id = self.add_job(run_id, 2, output_rows=[output_row()])
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.assertIsNotNone(lock)
        try:
            counts, error = clear_old_runs(self.pool, self.cutoff)
        finally:
            release_run_lock(lock)

        self.assertIsNone(error)
        self.assertEqual(counts["live_runs"], 1)
        self.assertEqual(counts["runs"], 0)
        self.assertIsNone(self.run_row(run_id)["cleared_at"])
        self.assertEqual(self.job_row(job_id)["output_rows"], [output_row()])

        counts, error = clear_old_runs(self.pool, self.cutoff)

        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)
        self.assertIsNotNone(self.run_row(run_id)["cleared_at"])
        self.assertIsNone(self.job_row(job_id)["output_rows"])

    def test_a_resume_that_takes_the_lock_while_purge_selects_keeps_the_run(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        job_id = self.add_job(run_id, 2, output_rows=[output_row()])
        real_old_run_ids = retention.old_run_ids
        held = []

        def old_run_ids_with_a_live_resume(pool, cutoff):
            lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
            self.assertIsNone(error)
            held.append(lock)
            return real_old_run_ids(pool, cutoff)

        with patch("enrichment.retention.old_run_ids", side_effect=old_run_ids_with_a_live_resume):
            counts, error = clear_old_runs(self.pool, self.cutoff)

        try:
            self.assertIsNone(error)
            self.assertEqual(counts["live_runs"], 1)
            self.assertIsNone(self.run_row(run_id)["cleared_at"])
            self.assertEqual(self.job_row(job_id)["output_rows"], [output_row()])
        finally:
            release_run_lock(held[0])

    def test_views_keep_counts_costs_and_failed_rows_of_an_expert_run_and_a_match_run(self):
        expert_run = self.add_run(self.cutoff - timedelta(days=1), expert="expert")
        match_run = self.add_run(self.cutoff - timedelta(days=1), expert="match")
        self.add_job(expert_run, 2, output_rows=[output_row(expert="expert"), output_row(expert="expert")],
                     cost=0.4)
        self.add_job(expert_run, 3, output_rows=[output_row(expert="expert", download_error="download: 404")],
                     error="download: 404", cost=0.2)
        self.add_job(match_run, 2, output_rows=[
            output_row(expert="expert_a", match_rank=1, match_percent=90),
            output_row(expert="expert_a", match_rank=1, match_percent=90),
            output_row(expert="expert_b", match_rank=2, match_percent=80),
        ], cost=0.7)

        before_jobs = self.view_rows("v_jobs")
        before_runs = self.view_rows("v_runs")
        before_experts = self.view_rows("v_job_experts")

        clear_old_runs(self.pool, self.cutoff)

        after_jobs = self.view_rows("v_jobs")
        after_runs = self.view_rows("v_runs")
        after_experts = self.view_rows("v_job_experts")
        self.assertEqual(len(after_jobs), len(before_jobs))
        self.assertEqual(self.job_view_identity(after_jobs), self.job_view_identity(before_jobs))
        self.assertEqual(self.run_view_identity(after_runs), self.run_view_identity(before_runs))
        self.assertEqual(self.expert_view_counts(after_experts), self.expert_view_counts(before_experts))

    def view_rows(self, view: str) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(f"SELECT * FROM {view} ORDER BY 1, 2").fetchall()

    def job_view_identity(self, rows: list[tuple]) -> list[tuple]:
        names = self.view_columns("v_jobs")
        values = []
        for row in rows:
            job = dict(zip(names, row))
            values.append((job["job_id"], job["status"], job["cost"], job["seconds"],
                           job["complaint_link"], job["error"] is not None))
        return sorted(values)

    def run_view_identity(self, rows: list[tuple]) -> list[tuple]:
        names = self.view_columns("v_runs")
        values = []
        for row in rows:
            run = dict(zip(names, row))
            values.append((run["run_id"], run["state"], run["jobs_total"], run["jobs_done"],
                           run["jobs_failed"], run["jobs_cost"], run["steps_cost"],
                           run["percent_done"]))
        return sorted(values)

    def expert_view_counts(self, rows: list[tuple]) -> list[tuple]:
        names = self.view_columns("v_job_experts")
        values = []
        for row in rows:
            item = dict(zip(names, row))
            values.append((item["job_id"], item["expert"], item["attorneys"], item["error"] is not None))
        return sorted(values)

    def view_columns(self, view: str) -> list[str]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = %s ORDER BY ordinal_position", (view,)
            ).fetchall()
        return [row[0] for row in rows]

    def test_a_partly_cleared_run_refuses_export_and_the_next_purge_finishes_it(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        first = self.add_job(run_id, 2, output_rows=[output_row()])
        second = self.add_job(run_id, 3, output_rows=[output_row(row_index=3)])
        marked, error = mark_run_cleared(self.pool, run_id)
        self.assertIsNone(error)
        self.assertTrue(marked)

        cleared, error = clear_run_job_batch(self.pool, run_id, batch_rows=1)

        self.assertIsNone(error)
        self.assertEqual(cleared, 1)
        result, error = export_run(FakeService(), self.pool, run_id, self.tmp.name)
        self.assertIsNone(result)
        self.assertTrue(error.startswith("export:"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, f"run_{run_id}.csv")))

        _, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNone(error)
        self.assertIsNone(self.job_row(first)["output_rows"])
        self.assertIsNone(self.job_row(second)["output_rows"])

    def test_a_resume_that_takes_the_lock_after_a_clear_stops_before_any_work(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1),
                              expert="ariel_cohen_emergency_medicine", status="stopped")
        self.add_job(run_id, 2, status="queued", output_rows=None, error=None, cost=0.0, attempts=0)
        real_acquire_run_lock = acquire_run_lock

        def acquire_after_a_purge_won_the_race(database_url, locked_run_id):
            _, purge_error = purge(self.pool, output_dir=self.tmp.name)
            self.assertIsNone(purge_error)
            return real_acquire_run_lock(database_url, locked_run_id)

        with patch("enrichment.pipeline.acquire_run_lock",
                   side_effect=acquire_after_a_purge_won_the_race):
            summary, error = resume_run(self.pool, None, None, run_id, None, 1, None)

        self.assertIsNone(summary)
        self.assertEqual(error, f"resume: run {run_id} was cleared after 90 days, "
                                "its answers are gone")

    def test_the_cleared_check_under_the_lock_refuses_a_cleared_run(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        self.assertIsNone(cleared_run_error(self.pool, run_id))

        purge(self.pool, output_dir=self.tmp.name)

        self.assertEqual(cleared_run_error(self.pool, run_id),
                         f"resume: run {run_id} was cleared after 90 days, its answers are gone")

    def test_two_purges_at_once_do_not_fight(self):
        self.add_one_of_each(self.cutoff - timedelta(days=1), "old")
        lock, error = acquire_purge_lock(TEST_DATABASE_URL)
        self.assertIsNone(error)
        self.assertIsNotNone(lock)
        try:
            counts, error = purge(self.pool, output_dir=self.tmp.name)
        finally:
            release_purge_lock(lock)

        self.assertIsNone(error)
        self.assertTrue(counts["skipped"])
        self.assertEqual(self.table_count("extracts"), 1)

        counts, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNone(error)
        self.assertFalse(counts.get("skipped", False))
        self.assertEqual(self.table_count("extracts"), 0)

    def test_db_tool_purge_says_so_and_exits_zero_when_a_purge_is_running(self):
        lock, error = acquire_purge_lock(TEST_DATABASE_URL)
        self.assertIsNone(error)
        try:
            with self.assertLogs(level="INFO") as logs:
                db_tool.run_purge(self.pool, dry_run=True)
        finally:
            release_purge_lock(lock)

        self.assertTrue(any("another purge is running" in line for line in logs.output))


class TestPurgeDryRunWholeDatabase(RetentionTestCase):

    ALL_TABLES = (
        "extracts", "ocr_texts", "readings", "reading_lookups", "matches", "match_checks",
        "screenings", "runs", "jobs", "job_steps", "tool_costs",
    )

    def table_snapshot(self) -> dict:
        snapshot = {}
        with self.pool.connection() as conn:
            for table in self.ALL_TABLES:
                rows = conn.execute(f"SELECT {table}::text FROM {table}").fetchall()
                snapshot[table] = sorted(row[0] for row in rows)
        return snapshot

    def seed_everything(self) -> None:
        old = self.cutoff - timedelta(days=1)
        self.add_one_of_each(old, "old")
        self.seeded_run_id = self.add_run(old)
        self.seeded_job_id = self.add_job(self.seeded_run_id, 2, output_rows=[output_row()])
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms) VALUES (%s, %s, 1, 'download', 'ok', %s, 1)",
                (self.seeded_run_id, self.seeded_job_id, old),
            )
            conn.execute("INSERT INTO tool_costs (tool, cost, ok, created_at) VALUES ('x', 0.1, true, %s)",
                         (old,))
        self.write_csv(f"run_{self.seeded_run_id}.csv", "old")

    def write_csv(self, name: str, text: str) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_a_dry_run_changes_no_table_and_no_file(self):
        self.seed_everything()
        before = self.table_snapshot()
        before_files = sorted(os.listdir(self.tmp.name))

        counts, error = purge(self.pool, output_dir=self.tmp.name, dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(self.table_snapshot(), before)
        self.assertEqual(sorted(os.listdir(self.tmp.name)), before_files)
        self.assertEqual(counts["runs"], 1)
        self.assertEqual(counts["jobs"], 1)
        self.assertEqual(counts["extracts"], 1)
        self.assertEqual(counts["csv_files"], 1)

    def test_a_failure_in_one_part_is_reported_and_the_other_parts_still_run(self):
        self.seed_everything()
        with self.pool.connection() as conn:
            conn.execute("DROP TABLE match_checks")

        counts, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNotNone(error)
        self.assertIn("match_checks", error)
        self.assertEqual(counts["extracts"], 1)
        self.assertEqual(counts["jobs"], 1)
        self.assertEqual(counts["csv_files"], 1)
        self.assertEqual(self.table_count("extracts"), 0)
        self.assertIsNone(self.job_row(self.seeded_job_id)["output_rows"])
        self.assertEqual([name for name in os.listdir(self.tmp.name) if name.endswith(".csv")], [])


class TestPurgeCsvFiles(RetentionTestCase):

    def write_file(self, name: str, text: str, age_days: float = 0) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        if age_days:
            stamp = self.cutoff.timestamp() - age_days * 86400
            os.utime(path, (stamp, stamp))
        return path

    def test_a_csv_of_an_old_run_is_deleted_but_other_files_are_kept(self):
        old_run = self.add_run(self.cutoff - timedelta(days=1))
        new_run = self.add_run(self.cutoff + timedelta(days=1))
        self.set_cleared(old_run)
        old_csv = self.write_file(f"run_{old_run}.csv", "old")
        new_csv = self.write_file(f"run_{new_run}.csv", "new", age_days=120)
        notes = self.write_file("notes.csv", "keep", age_days=120)
        other = self.write_file(f"run_{old_run}.txt", "keep", age_days=120)

        deleted, error = purge_csv_files(self.pool, self.cutoff, self.tmp.name)

        self.assertEqual(deleted, 1)
        self.assertIsNone(error)
        self.assertFalse(os.path.exists(old_csv))
        self.assertTrue(os.path.exists(new_csv))
        self.assertTrue(os.path.exists(notes))
        self.assertTrue(os.path.exists(other))

    def test_a_csv_without_a_run_row_goes_by_its_own_file_time(self):
        missing_old = self.write_file("run_987654.csv", "old", age_days=120)
        missing_new = self.write_file("run_987655.csv", "new")

        deleted, error = purge_csv_files(self.pool, self.cutoff, self.tmp.name)

        self.assertEqual(deleted, 1)
        self.assertIsNone(error)
        self.assertFalse(os.path.exists(missing_old))
        self.assertTrue(os.path.exists(missing_new))

    def test_an_old_run_not_cleared_yet_keeps_its_csv_for_the_next_purge(self):
        old_run = self.add_run(self.cutoff - timedelta(days=1))
        old_csv = self.write_file(f"run_{old_run}.csv", "old")

        deleted, error = purge_csv_files(self.pool, self.cutoff, self.tmp.name)

        self.assertEqual(deleted, 0)
        self.assertIsNone(error)
        self.assertTrue(os.path.exists(old_csv))

    def test_a_live_old_run_keeps_its_csv_until_it_stops(self):
        old_run = self.add_run(self.cutoff - timedelta(days=1))
        old_csv = self.write_file(f"run_{old_run}.csv", "old")
        lock, error = acquire_run_lock(TEST_DATABASE_URL, old_run)
        self.assertIsNone(error)
        self.assertIsNotNone(lock)
        try:
            counts, error = purge(self.pool, output_dir=self.tmp.name, dry_run=True)
            self.assertIsNone(error)
            self.assertEqual(counts["live_runs"], 1)
            self.assertEqual(counts["csv_files"], 0)
            counts, error = purge(self.pool, output_dir=self.tmp.name)
            self.assertIsNone(error)
            self.assertEqual(counts["csv_files"], 0)
            self.assertTrue(os.path.exists(old_csv))
            self.assertIsNone(self.run_row(old_run)["cleared_at"])
        finally:
            release_run_lock(lock)

        counts, error = purge(self.pool, output_dir=self.tmp.name, dry_run=True)
        self.assertIsNone(error)
        self.assertEqual(counts["csv_files"], 1)
        self.assertTrue(os.path.exists(old_csv))

        counts, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNone(error)
        self.assertEqual(counts["csv_files"], 1)
        self.assertFalse(os.path.exists(old_csv))
        self.assertIsNotNone(self.run_row(old_run)["cleared_at"])

    def test_dry_run_counts_csv_files_but_deletes_nothing(self):
        old_run = self.add_run(self.cutoff - timedelta(days=1))
        old_csv = self.write_file(f"run_{old_run}.csv", "old")

        deleted, error = purge_csv_files(self.pool, self.cutoff, self.tmp.name, dry_run=True)

        self.assertEqual(deleted, 1)
        self.assertIsNone(error)
        self.assertTrue(os.path.exists(old_csv))

    def test_a_missing_folder_is_not_an_error(self):
        deleted, error = purge_csv_files(self.pool, self.cutoff, os.path.join(self.tmp.name, "gone"))

        self.assertEqual(deleted, 0)
        self.assertIsNone(error)


class TestPurgeLeavesNothingPersonal(RetentionTestCase):

    def marker_rows(self, marker: str) -> dict:
        found = {}
        with self.pool.connection() as conn:
            for table in SEARCHED_TABLES:
                row = conn.execute(
                    f"SELECT count(*) FROM {table} WHERE {table}::text LIKE %s",
                    (f"%{marker}%",),
                ).fetchone()
                found[table] = row[0]
        return found

    def test_every_old_text_and_json_field_loses_the_marker(self):
        old = self.cutoff - timedelta(days=1)
        self.add_extract("https://example.test/marked.pdf", old,
                         extract={"attorneys": [{"first_name": MARKER}], "summary": MARKER})
        with self.pool.connection() as conn:
            conn.execute("UPDATE extracts SET prompt_version = %s", (MARKER,))
        self.add_ocr_text("https://example.test/marked-ocr.pdf", old)
        with self.pool.connection() as conn:
            conn.execute("UPDATE ocr_texts SET text = %s", (MARKER,))
        self.add_reading("https://example.test/marked-reading.pdf", old)
        with self.pool.connection() as conn:
            conn.execute("UPDATE readings SET reading = %s", (Jsonb({"summary": MARKER}),))
        self.add_reading_lookup("https://example.test/marked-lookup.pdf", old)
        with self.pool.connection() as conn:
            conn.execute("UPDATE reading_lookups SET search_query = %s, email = %s", (MARKER, MARKER))
        self.add_screening("https://example.test/marked-screening", old)
        with self.pool.connection() as conn:
            conn.execute("UPDATE screenings SET input_row = %s, raw_reply = %s", (Jsonb({"a": MARKER}), MARKER))
        self.add_match("https://example.test/marked-match.pdf", old)
        with self.pool.connection() as conn:
            conn.execute("UPDATE matches SET matches = %s, dropped = %s, raw = %s",
                         (Jsonb([{"note": MARKER}]), Jsonb([MARKER]), Jsonb({"raw": MARKER})))
        self.add_check("https://example.test/marked-check.pdf", old, band=MARKER)
        marked_run = self.add_run(self.cutoff - timedelta(days=1))
        self.add_job(marked_run, 2, output_rows=[output_row(case_name_short=MARKER)],
                     input_row={"row_index": 2, LINK: "https://example.test/2.pdf",
                                "Plaintiff Name": MARKER})
        self.assertGreater(self.marker_rows(MARKER)["extracts"], 0)

        _, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNone(error)
        found = self.marker_rows(MARKER)
        for table in SEARCHED_TABLES:
            with self.subTest(table=table):
                self.assertEqual(found[table], 0)

    def test_the_never_touched_tables_keep_their_marker_and_their_rows(self):
        old = self.cutoff - timedelta(days=1)
        marked_run = self.add_run(old)
        marked_job = self.add_job(marked_run, 2)
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO job_steps (run_id, job_id, attempt, step, status, started_at, "
                "duration_ms, detail) VALUES (%s, %s, 1, 'download', 'ok', now(), 1, %s)",
                (marked_run, marked_job, MARKER),
            )
            conn.execute("INSERT INTO tool_costs (tool, cost, ok) VALUES (%s, %s, true)",
                         (MARKER, 0.1))
            conn.execute(
                "INSERT INTO smartlead_emails (stats_id, subject, body) VALUES (%s, %s, %s)",
                ("stats-1", MARKER, MARKER),
            )
        with self.pool.connection() as conn:
            conn.execute("UPDATE job_steps SET started_at = %s", (old,))
            conn.execute("UPDATE tool_costs SET created_at = %s", (old,))
        before_steps = self.table_count("job_steps")
        before_costs = self.table_count("tool_costs")
        before_emails = self.table_count("smartlead_emails")

        purge(self.pool, output_dir=self.tmp.name)

        self.assertEqual(self.table_count("job_steps"), before_steps)
        self.assertEqual(self.table_count("tool_costs"), before_costs)
        self.assertEqual(self.table_count("smartlead_emails"), before_emails)
        with self.pool.connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM job_steps WHERE detail = %s", (MARKER,)).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM tool_costs WHERE tool = %s", (MARKER,)).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM smartlead_emails WHERE subject = %s", (MARKER,)).fetchone()[0], 1)


class TestRetainedErrorLabels(RetentionTestCase):

    def test_an_email_in_an_old_error_is_removed_from_both_retained_columns(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        email = "zelda.marchetti@example-firm.test"
        job_id = self.add_job(
            run_id, 2, error=f"extract: failed for {email}",
            output_rows=[output_row(extract_error=f"extract: failed for {email}")],
        )

        purge(self.pool, output_dir=self.tmp.name)

        job = self.job_row(job_id)
        self.assertEqual(job["error"], "extract")
        self.assertEqual(job["cleared"], [{"expert": "expert", "error": "extract"}])
        retained = f"{job['error']} {job['cleared']}"
        self.assertNotIn("zelda", retained)
        self.assertNotIn("@", retained)

    def test_an_unknown_error_prefix_becomes_the_safe_word_error(self):
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        job_id = self.add_job(run_id, 2, error="zelda.marchetti@example-firm.test: boom",
                              output_rows=[output_row(extract_error="zelda.marchetti@example-firm.test: boom")])
        self.set_cleared(run_id)

        clear_run_job_batch(self.pool, run_id)

        job = self.job_row(job_id)
        self.assertEqual(job["error"], "error")
        self.assertEqual(job["cleared"], [{"expert": "expert", "error": "error"}])

    def test_the_database_error_message_keeps_no_row_value(self):
        error = psycopg.errors.UndefinedTable("relation zelda.marchetti@example-firm.test does not exist")

        message = db_message(error)

        self.assertNotIn("zelda", message)
        self.assertNotIn("@", message)
        self.assertNotIn("does not exist", message)


class TestExportSharesTheRunLock(RetentionTestCase):

    def add_output_run(self) -> int:
        run_id = self.add_run(self.cutoff - timedelta(days=1))
        self.add_job(run_id, 2, output_rows=[output_row(case_name_short="Smith v Jones")])
        return run_id

    def stub_write_table(self, service, sheet_id, tab, header, rows):
        self.writes.append((tab, len(rows)))
        return (len(rows) * len(header), None)

    def setUp(self):
        super().setUp()
        self.writes = []

    def test_purge_cannot_clear_the_run_at_the_export_write_boundary(self):
        run_id = self.add_output_run()
        purges = []
        real_save_csv = save_csv

        def save_then_purge(path, text):
            counts, error = purge(self.pool, output_dir=self.tmp.name)
            self.assertIsNone(error)
            purges.append(counts)
            return real_save_csv(path, text)

        with patch("enrichment.export.save_csv", side_effect=save_then_purge), \
                patch("enrichment.export.write_table", side_effect=self.stub_write_table):
            result, error = export_run(None, self.pool, run_id, self.tmp.name)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)
        self.assertEqual(len(purges), 1)
        self.assertEqual(purges[0]["live_runs"], 1)
        self.assertEqual(purges[0]["runs"], 0)
        self.assertEqual(purges[0]["jobs"], 0)
        self.assertEqual(purges[0]["csv_files"], 0)
        self.assertEqual(self.writes, [("Output", 1)])
        with open(os.path.join(self.tmp.name, f"run_{run_id}.csv"), encoding="utf-8") as f:
            self.assertIn("Smith v Jones", f.read())
        self.assertIsNone(self.run_row(run_id)["cleared_at"])

        counts, error = purge(self.pool, output_dir=self.tmp.name)

        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)
        result, error = export_run(None, self.pool, run_id, self.tmp.name)
        self.assertIsNone(result)
        self.assertTrue(error.startswith("export:"))

    def test_an_export_does_not_reacquire_a_lock_the_caller_holds(self):
        run_id = self.add_output_run()
        lock, error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(error)
        self.assertIsNotNone(lock)
        try:
            with patch("enrichment.export.write_table", side_effect=self.stub_write_table):
                result, error = export_run(None, self.pool, run_id, self.tmp.name,
                                           lock_connection=lock)
        finally:
            release_run_lock(lock)

        self.assertIsNone(error)
        self.assertEqual(result["rows"], 1)
        self.assertEqual(self.writes, [("Output", 1)])


class TestClearedRunIsNewAgain(RetentionTestCase):

    def test_a_complaint_whose_saved_answer_was_deleted_is_new_in_the_next_plan(self):
        url = "https://example.test/plan.pdf"
        self.add_extract(url, self.cutoff - timedelta(days=1), expert="expert",
                         extract={"attorneys": [], "expert_fit": "strong_fit"})
        rows = [{"row_index": 2, LINK: url}]

        before = plan_rows(self.pool, rows, "expert", "v1", False)

        self.assertEqual(before, ["cached"])

        purge(self.pool, output_dir=self.tmp.name)

        after = plan_rows(self.pool, rows, "expert", "v1", False)

        self.assertEqual(after, ["new"])


class TestClearedRunRefusals(RetentionTestCase):

    def setUp(self):
        super().setUp()
        self.run_id = self.add_run(self.cutoff - timedelta(days=1))
        self.add_job(self.run_id, 2, output_rows=[output_row()])
        counts, error = purge(self.pool, output_dir=self.tmp.name)
        self.assertIsNone(error)
        self.assertEqual(counts["runs"], 1)

    def test_export_refuses_a_cleared_run_and_writes_no_csv_or_tab(self):
        service = FakeService()
        csv_path = os.path.join(self.tmp.name, f"run_{self.run_id}.csv")
        with open(csv_path, "w", encoding="utf-8") as f:
            f.write("keep me")

        result, error = export_run(service, self.pool, self.run_id, self.tmp.name)

        self.assertIsNone(result)
        self.assertEqual(error, f"export: run {self.run_id} was cleared after 90 days, "
                               "its answers are gone")
        self.assertEqual(service.calls, [])
        with open(csv_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "keep me")

    def test_export_refuses_a_partly_cleared_run(self):
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET cleared_at = now() WHERE id = %s", (self.run_id,))
            conn.execute("UPDATE jobs SET cleared = NULL, output_rows = %s WHERE run_id = %s",
                         (Jsonb([output_row()]), self.run_id))
        service = FakeService()

        result, error = export_run(service, self.pool, self.run_id, self.tmp.name)

        self.assertIsNone(result)
        self.assertTrue(error.startswith("export:"))
        self.assertEqual(service.calls, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, f"run_{self.run_id}.csv")))

    def test_resume_refuses_a_cleared_run(self):
        details, error = resume_details(self.pool, self.run_id, None)

        self.assertIsNone(details)
        self.assertEqual(error, f"resume: run {self.run_id} was cleared after 90 days, "
                                "its answers are gone")

    def test_retry_refuses_a_cleared_run(self):
        plan, error = retry_plan(self.pool, self.run_id)

        self.assertIsNone(plan)
        self.assertEqual(error, f"retry: run {self.run_id} was cleared after 90 days, "
                                "its answers are gone")

    def test_board_resume_refuses_a_cleared_run(self):
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE runs SET settings = %s WHERE id = %s",
                (Jsonb({"board": {"sheet_id": "sheet", "tab": "Board", "row_index": 2,
                                  "expert_label": "expert"}}), self.run_id),
            )

        summary, error = resume_board_run(self.pool, None, None, None, self.run_id, None, 1, None,
                                          self.tmp.name)

        self.assertIsNone(summary)
        self.assertTrue(error.startswith("resume:"))
        self.assertIn("cleared after 90 days", error)


if __name__ == "__main__":
    unittest.main()
