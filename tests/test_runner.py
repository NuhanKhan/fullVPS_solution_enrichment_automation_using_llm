import json
import os
import subprocess
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.format_output import SPEC_COLUMNS
from enrichment.job_queue import (
    add_jobs,
    claim_job,
    create_run,
    finish_job,
    run_output,
    run_progress,
)
from enrichment.pipeline import resume_run
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.runner import CostGate, run_workers
from enrichment.steps import StepRecorder, now_utc
from enrichment.store import load_extract, load_ocr_text, save_extract

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 16

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

LINK = "Complaint Link"
EXPERT = "expert-a"

COST_PER_CALL = 0.01

EXTRACT_REPLY = {
    "attorneys": [
        {
            "first_name": "Ann",
            "last_name": "Lee",
            "email": "ann@example.com",
            "phone": "",
            "address": "",
        }
    ],
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "not_fit",
    "outreach_one_liner": "A useful opening line.",
}

# A fit case with no email, so an enabled lookup would make a second paid call.
NO_EMAIL_REPLY = {
    "attorneys": [
        {"first_name": "Ann", "last_name": "Lee", "email": None, "phone": "", "address": ""},
    ],
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "possible_fit",
    "outreach_one_liner": "A useful opening line.",
}

# The expert template needs both placeholders extract.py fills in. The lookup template is filled too,
# so an accidentally enabled lookup reaches the fake client instead of stopping on a prompt error.
ONELINER_RULES = {
    "openers": ["I came across", "I stumbled upon"],
    "tail": "and wanted to connect about expert review.",
    "generic_issue": "the issues alleged",
    "generic_suits": ["other", "non_relevant_case"],
}

PROMPTS = {
    "expert": "{{pdf_text}} opener {{opener_number}}",
    "expert_version": "v1",
    "lookup_system": "look up the email",
    "lookup_user": "{{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
    "lookup_rule": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
    "fit_field": "expert_fit",
    "oneliner_rules": ONELINER_RULES,
}

# A blank one-liner, and two attorneys at the same firm where the second has no phone.
FALLBACK_REPLY = {
    "attorneys": [
        {"first_name": "Ann", "last_name": "Lee", "email": "ann@example.com",
         "phone": "555-0100", "address": "1 Main Street, Suite 200"},
        {"first_name": "Bo", "last_name": "Diaz", "email": None,
         "phone": "", "address": "1 main street suite 200"},
    ],
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "not_fit",
    "nature_of_suit": "other",
    "outreach_one_liner": None,
}

NATIVE_TEXT_COST = 0.0


class FakeUsage:

    def __init__(self, cost: float):
        self.cost = cost


class FakeMessage:

    def __init__(self, content: str):
        self.content = content


class FakeChoice:

    def __init__(self, content: str):
        self.message = FakeMessage(content)


class FakeResponse:

    def __init__(self, content: str, cost: float):
        self.choices = [FakeChoice(content)]
        self.usage = FakeUsage(cost)
        self.provider = "CoreWeave"


class FakeCompletions:
    """Stands in for client.chat.completions. Counts calls and can crash on one row."""

    def __init__(self, reply: dict, cost: float, fail_marker: str | None = None):
        self.reply = reply
        self.cost = cost
        self.fail_marker = fail_marker
        self.calls = 0
        self.lock = threading.Lock()

    def create(self, **kwargs) -> FakeResponse:
        with self.lock:
            self.calls += 1
        prompt = kwargs["messages"][0]["content"]
        if self.fail_marker is not None and self.fail_marker in prompt:
            raise RuntimeError("fake client crash")
        return FakeResponse(json.dumps(self.reply), self.cost)


class FakeOpenRouter:

    def __init__(self, reply: dict = EXTRACT_REPLY, cost: float = COST_PER_CALL,
                 fail_marker: str | None = None):
        completion = FakeCompletions(reply, cost, fail_marker)
        self.chat = SimpleNamespace(completions=completion)

    @property
    def calls(self) -> int:
        return self.chat.completions.calls


def native_text(client, url: str, steps=None, no_ocr: bool = False, month=None) -> dict:
    return {"text": f"complaint text {url}", "source": "native", "error": None, "cost": NATIVE_TEXT_COST}


def make_rows(count: int, urls: dict[int, str] | None = None) -> list[dict]:
    rows = []
    for offset in range(count):
        row_index = 2 + offset
        url = f"https://example.com/{row_index}.pdf"
        if urls and row_index in urls:
            url = urls[row_index]
        rows.append({"row_index": row_index, LINK: url, "Case": f"case {row_index}"})
    return rows


def cached_entry(row: dict, extract: dict | None = None) -> dict:
    return {
        "url": row[LINK],
        "expert": EXPERT,
        "prompt_version": PROMPTS["expert_version"],
        "source": "native",
        "cost": COST_PER_CALL,
        "email_lookup": True,
        "extract": extract or {"attorneys": [], "expert_fit": "not_fit"},
    }


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class RunWorkersTestCase(unittest.TestCase):
    """The set-up and helpers. It holds no test, so a class that uses it does not run them twice."""

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

        patcher = patch("enrichment.pipeline.get_pdf_text", side_effect=native_text)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def make_run(self, rows: list[dict], expert: str = EXPERT, settings: dict | None = None) -> int:
        stored_settings = settings if settings is not None else {"lookup_enabled": False, "prompt_change": "stop"}
        run_id, error = create_run(self.pool, "sheet", "Input", "Output", expert, stored_settings)
        self.assertIsNone(error)
        added, error = add_jobs(self.pool, run_id, rows)
        self.assertIsNone(error)
        self.assertEqual(added, len(rows))
        return run_id

    def run_rows(self, rows: list[dict], workers: int, openrouter: FakeOpenRouter,
                 max_cost: float | None = None) -> tuple[int, dict | None, str | None]:
        run_id = self.make_run(rows)
        summary, error = run_workers(
            self.pool, None, openrouter, PROMPTS, EXPERT, run_id, workers,
            lookup_enabled=False, redo_changed=False, max_cost=max_cost,
        )
        return run_id, summary, error

    def job_rows(self, run_id: int) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT row_index, status, output_rows, cost, error FROM jobs WHERE run_id = %s ORDER BY row_index",
                (run_id,),
            ).fetchall()

    def step_rows(self, job_id: int) -> list[tuple]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT step, status, cost, detail FROM job_steps WHERE job_id = %s ORDER BY id",
                (job_id,),
            ).fetchall()

    def run_status(self, run_id: int) -> str:
        with self.pool.connection() as conn:
            return conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,)).fetchone()[0]

    def output_row_indexes(self, run_id: int) -> list[int]:
        output, error = run_output(self.pool, run_id)
        self.assertIsNone(error)
        return [row["row_index"] for row in output]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunWorkers(RunWorkersTestCase):

    def test_every_finished_row_has_the_three_spec_columns_even_when_they_are_blank(self):
        run_id, _summary, error = self.run_rows(make_rows(1), 1, FakeOpenRouter())

        self.assertIsNone(error)
        output, _error = run_output(self.pool, run_id)
        self.assertEqual([output[0][column] for column in SPEC_COLUMNS], ["", "", ""])

    def test_twenty_rows_with_five_workers_are_each_processed_once(self):
        rows = make_rows(20)
        openrouter = FakeOpenRouter()

        run_id, summary, error = self.run_rows(rows, workers=5, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 20)
        self.assertEqual(self.output_row_indexes(run_id), [row["row_index"] for row in rows])
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["done"] * 20)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(summary["processed"], 20)
        self.assertEqual(summary["failed"], 0)
        self.assertAlmostEqual(summary["cost_usd"], 20 * COST_PER_CALL, places=4)

    def test_one_worker_gives_the_same_output_as_five_workers(self):
        rows = make_rows(8)

        one_run, _, one_error = self.run_rows(rows, workers=1, openrouter=FakeOpenRouter())
        self.assertIsNone(one_error)
        one_output, error = run_output(self.pool, one_run)
        self.assertIsNone(error)

        with self.pool.connection() as conn:
            conn.execute("DELETE FROM extracts")

        five_run, _, five_error = self.run_rows(rows, workers=5, openrouter=FakeOpenRouter())
        self.assertIsNone(five_error)
        five_output, error = run_output(self.pool, five_run)
        self.assertIsNone(error)

        self.assertEqual(five_output, one_output)

    def test_cached_rows_make_no_llm_call(self):
        rows = make_rows(10)
        for row in rows[:5]:
            saved, error = save_extract(self.pool, cached_entry(row))
            self.assertIsNone(error)
            self.assertTrue(saved)
        openrouter = FakeOpenRouter()

        run_id, summary, error = self.run_rows(rows, workers=3, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 5)
        self.assertEqual(len(self.output_row_indexes(run_id)), 10)
        self.assertEqual(summary["processed"], 10)

    def test_fresh_extract_is_cached_with_the_fallback_and_shared_contacts(self):
        rows = make_rows(1)
        openrouter = FakeOpenRouter(reply=FALLBACK_REPLY)

        run_id, summary, error = self.run_rows(rows, workers=1, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        cached, error = load_extract(self.pool, EXPERT, rows[0][LINK])
        self.assertIsNone(error)
        extract = cached["extract"]
        self.assertEqual(
            extract["outreach_one_liner"],
            "I came across A v B involving the issues alleged.",
        )
        self.assertEqual(
            extract["extract_warning"],
            "outreach_one_liner was blank, filled from the fallback",
        )
        second = extract["attorneys"][1]
        self.assertEqual(second["phone"], "555-0100")
        self.assertEqual(second["address"], "1 main street suite 200")

        output, error = run_output(self.pool, run_id)
        self.assertIsNone(error)
        self.assertEqual(
            output[0]["outreach_one_liner"],
            "I came across A v B involving the issues alleged.",
        )

    def test_ocr_text_is_saved_before_the_extract_call(self):
        rows = make_rows(1)

        def ocr_text(client, url: str, steps=None, no_ocr: bool = False, month=None) -> dict:
            return {"text": "scanned page text", "source": "ocr", "error": None, "cost": 0.02}

        with patch("enrichment.pipeline.get_pdf_text", side_effect=ocr_text):
            run_id, _, error = self.run_rows(
                rows, workers=1, openrouter=FakeOpenRouter(reply={"attorneys": "not a list"}),
            )

        self.assertIsNone(error)
        stored, error = load_ocr_text(self.pool, rows[0][LINK])
        self.assertIsNone(error)
        self.assertEqual(stored["text"], "scanned page text")
        self.assertAlmostEqual(stored["cost"], 0.02)

        output, error = run_output(self.pool, run_id)
        self.assertIsNone(error)
        self.assertTrue(output[0]["extract_error"].startswith("validate:"))

    def test_max_cost_stops_claiming_new_jobs(self):
        rows = make_rows(30)
        openrouter = FakeOpenRouter()

        run_id, summary, error = self.run_rows(rows, workers=5, openrouter=openrouter, max_cost=0.05)

        self.assertIsNone(error)
        progress, progress_error = run_progress(self.pool, run_id)
        self.assertIsNone(progress_error)
        self.assertGreaterEqual(progress["queued"], 25)
        self.assertEqual(self.run_status(run_id), "stopped")
        self.assertTrue(summary["stopped_early"])

    def test_resume_finishes_the_remaining_jobs(self):
        rows = make_rows(4)
        openrouter = FakeOpenRouter()

        run_id, first_summary, error = self.run_rows(rows, workers=1, openrouter=openrouter, max_cost=0.02)
        self.assertIsNone(error)
        self.assertTrue(first_summary["stopped_early"])

        _, error = run_workers(
            self.pool, None, openrouter, PROMPTS, EXPERT, run_id, 2,
            lookup_enabled=False, redo_changed=False, max_cost=None,
        )

        self.assertIsNone(error)
        progress, progress_error = run_progress(self.pool, run_id)
        self.assertIsNone(progress_error)
        self.assertEqual(progress["queued"], 0)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(self.output_row_indexes(run_id), [row["row_index"] for row in rows])

    def test_resume_uses_the_expert_stored_on_the_run(self):
        rows = make_rows(1)
        run_id = self.make_run(rows, expert="stored-expert")
        seen = []

        def fake_load_prompts(expert: str) -> tuple[dict, None]:
            seen.append(expert)
            return PROMPTS, None

        with patch("enrichment.pipeline.load_prompts", side_effect=fake_load_prompts):
            summary, error = resume_run(self.pool, None, FakeOpenRouter(), run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(seen, ["stored-expert"])
        output, output_error = run_output(self.pool, run_id)
        self.assertIsNone(output_error)
        self.assertEqual(output[0]["expert"], "stored-expert")
        self.assertEqual(summary["processed"], 1)

    def test_resume_keeps_email_lookup_off_when_the_run_had_it_off(self):
        rows = make_rows(2)
        run_id = self.make_run(rows, settings={"lookup_enabled": False, "prompt_change": "stop"})
        openrouter = FakeOpenRouter(reply=NO_EMAIL_REPLY)

        with patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)):
            summary, error = resume_run(self.pool, None, openrouter, run_id, None, 2, None)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 2)
        self.assertEqual(summary["processed"], 2)

    def test_resume_with_a_different_expert_is_an_error(self):
        run_id = self.make_run(make_rows(1), expert=EXPERT)
        openrouter = FakeOpenRouter()

        summary, error = resume_run(self.pool, None, openrouter, run_id, "other-expert", 1, None)

        self.assertIsNone(summary)
        self.assertIn("expert", error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.run_status(run_id), "running")

    def test_resume_of_unknown_run_is_an_error(self):
        openrouter = FakeOpenRouter()

        summary, error = resume_run(self.pool, None, openrouter, 999999, None, 1, None)

        self.assertIsNone(summary)
        self.assertIn("not found", error)
        self.assertEqual(openrouter.calls, 0)

    def test_resume_of_finished_run_is_an_error_and_starts_no_workers(self):
        run_id = self.make_run(make_rows(1))
        _, error = run_workers(
            self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None,
        )
        self.assertIsNone(error)
        self.assertEqual(self.run_status(run_id), "finished")
        openrouter = FakeOpenRouter()

        summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(summary)
        self.assertIn("finished", error)
        self.assertEqual(openrouter.calls, 0)

    def test_a_row_that_raises_inside_a_worker_does_not_stop_the_others(self):
        rows = make_rows(4, urls={3: "https://example.com/crash.pdf"})
        openrouter = FakeOpenRouter(fail_marker="crash.pdf")

        run_id, summary, error = self.run_rows(rows, workers=2, openrouter=openrouter)

        self.assertIsNone(error)
        jobs = self.job_rows(run_id)
        self.assertEqual([job[1] for job in jobs], ["done"] * 4)
        failed = [job for job in jobs if job[4] is not None]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0][0], 3)
        self.assertTrue(failed[0][4].startswith("worker:"))
        self.assertEqual(self.output_row_indexes(run_id), [2, 4, 5])
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(summary["failed"], 1)

    def test_job_error_holds_the_download_error(self):
        def download_failed(client, url: str, steps=None, no_ocr: bool = False, month=None) -> dict:
            return {"text": "", "source": "", "error": "download: 404 Not Found", "cost": 0.0}

        with patch("enrichment.pipeline.get_pdf_text", side_effect=download_failed):
            run_id, summary, error = self.run_rows(make_rows(1), workers=1, openrouter=FakeOpenRouter())

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(self.job_rows(run_id)[0][4], "download: 404 Not Found")

    def test_job_error_holds_the_extract_error(self):
        openrouter = FakeOpenRouter(reply={"attorneys": "not a list"})

        run_id, summary, error = self.run_rows(make_rows(1), workers=1, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        self.assertTrue(self.job_rows(run_id)[0][4].startswith("validate:"))

    def test_warning_is_not_a_job_error(self):
        openrouter = FakeOpenRouter(reply=FALLBACK_REPLY)

        run_id, summary, error = self.run_rows(make_rows(1), workers=1, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["warnings"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertIsNone(self.job_rows(run_id)[0][4])

    def test_killed_row_keeps_the_steps_it_finished(self):
        run_id = self.make_run(make_rows(1))
        job, claim_error = claim_job(self.pool, run_id)
        self.assertIsNone(claim_error)
        env = {
            **os.environ,
            "STEP_CRASH_DATABASE_URL": TEST_DATABASE_URL,
            "STEP_CRASH_RUN_ID": str(job["run_id"]),
            "STEP_CRASH_JOB_ID": str(job["id"]),
            "STEP_CRASH_ATTEMPT": str(job["attempt"]),
        }

        completed = subprocess.run(
            [sys.executable, "-m", "tests.step_crash_child"],
            env=env, timeout=60, capture_output=True, text=True, check=False,
        )

        self.assertEqual(completed.returncode, 7, completed.stderr)
        jobs = self.job_rows(run_id)
        self.assertEqual(jobs[0][1], "working")
        self.assertEqual(float(jobs[0][3]), 0.0)
        steps = self.step_rows(job["id"])
        self.assertEqual([row[0] for row in steps], ["cache", "download", "native_text", "extract"])
        self.assertEqual(steps[-1][3], "not_fit, 0 attorneys")
        self.assertAlmostEqual(float(steps[-1][2]), 0.01)

    def test_on_progress_sees_every_finished_job_and_the_run_total(self):
        rows = make_rows(30)
        seen = []
        run_id = self.make_run(rows)

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 3,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            on_progress=lambda done, total: seen.append((done, total)),
        )

        self.assertIsNone(error)
        self.assertEqual(sorted(done for done, total in seen), list(range(1, 31)))
        self.assertEqual({total for done, total in seen}, {30})
        self.assertEqual(summary["processed"], 30)

    def test_a_shared_gate_stops_a_run_at_the_board_cost_total(self):
        gate = CostGate(0.01)
        run_id = self.make_run(make_rows(5))

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None, gate=gate,
        )

        self.assertIsNone(error)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(summary["processed"], 1)
        self.assertAlmostEqual(gate.total(), COST_PER_CALL, places=4)

        second_run_id = self.make_run(make_rows(5))
        second_summary, second_error = run_workers(
            self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, second_run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None, gate=gate,
        )

        self.assertIsNone(second_error)
        self.assertTrue(second_summary["stopped_early"])
        self.assertEqual(second_summary["processed"], 0)
        self.assertEqual(self.run_status(second_run_id), "stopped")

    def test_run_workers_refuses_a_run_another_process_holds(self):
        rows = make_rows(2)
        run_id = self.make_run(rows)
        openrouter = FakeOpenRouter()
        held, lock_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(lock_error)
        self.addCleanup(release_run_lock, held)

        summary, error = run_workers(
            self.pool, None, openrouter, PROMPTS, EXPERT, run_id, 2,
            lookup_enabled=False, redo_changed=False, max_cost=None,
        )

        self.assertIsNone(summary)
        self.assertIn("another process", error)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["queued", "queued"])

    def test_lock_is_released_when_a_worker_fails(self):
        rows = make_rows(1, urls={2: "https://example.com/crash.pdf"})
        openrouter = FakeOpenRouter(fail_marker="crash.pdf")

        run_id, summary, error = self.run_rows(rows, workers=1, openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        connection, lock_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(lock_error)
        self.assertIsNotNone(connection)
        release_run_lock(connection)

    def test_resume_requeues_working_jobs_right_away(self):
        rows = make_rows(2)
        run_id = self.make_run(rows)
        claimed, claim_error = claim_job(self.pool, run_id)
        self.assertIsNone(claim_error)
        self.assertEqual(claimed["row_index"], 2)
        openrouter = FakeOpenRouter()

        with patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)):
            summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["done", "done"])
        self.assertEqual(openrouter.calls, 2)
        self.assertEqual(summary["processed"], 2)

    def test_resume_does_not_touch_done_jobs(self):
        rows = make_rows(3)
        run_id = self.make_run(rows)
        first, _ = claim_job(self.pool, run_id)
        finish_job(self.pool, first["id"], [{"row_index": 2, "marker": "kept"}], 0.5, None)
        second, _ = claim_job(self.pool, run_id)
        finish_job(self.pool, second["id"], [{"row_index": 3, "marker": "kept"}], 0.25, None)
        openrouter = FakeOpenRouter()

        with patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)):
            summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(error)
        self.assertEqual(openrouter.calls, 1)
        jobs = self.job_rows(run_id)
        self.assertEqual(jobs[0][1], "done")
        self.assertEqual(jobs[0][2], [{"row_index": 2, "marker": "kept"}])
        self.assertAlmostEqual(jobs[0][3], 0.5)
        self.assertEqual(jobs[1][2], [{"row_index": 3, "marker": "kept"}])
        self.assertAlmostEqual(jobs[1][3], 0.25)
        self.assertEqual(summary["processed"], 1)
        self.assertAlmostEqual(summary["cost_usd"], COST_PER_CALL, places=4)

    def test_resume_refused_while_the_run_is_worked_on_requeues_nothing(self):
        rows = make_rows(2)
        run_id = self.make_run(rows)
        claimed, _ = claim_job(self.pool, run_id)
        held, lock_error = acquire_run_lock(TEST_DATABASE_URL, run_id)
        self.assertIsNone(lock_error)
        self.addCleanup(release_run_lock, held)
        openrouter = FakeOpenRouter()

        with patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)):
            summary, error = resume_run(self.pool, None, openrouter, run_id, None, 1, None)

        self.assertIsNone(summary)
        self.assertIn("another process", error)
        self.assertEqual(openrouter.calls, 0)
        jobs = self.job_rows(run_id)
        self.assertEqual(jobs[0][0], claimed["row_index"])
        self.assertEqual(jobs[0][1], "working")
        self.assertEqual(jobs[1][1], "queued")

    def test_progress_on_resume_counts_jobs_done_before(self):
        rows = make_rows(5)
        run_id = self.make_run(rows)
        for _ in range(3):
            job, _ = claim_job(self.pool, run_id)
            finish_job(self.pool, job["id"], [{"row_index": job["row_index"]}], COST_PER_CALL, None)
        seen = []

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            on_progress=lambda done, total: seen.append((done, total)),
        )

        self.assertIsNone(error)
        self.assertEqual(sorted(seen), [(4, 5), (5, 5)])
        self.assertEqual(summary["processed"], 2)

    def test_worker_threads_carry_the_run_id(self):
        rows = make_rows(2)
        run_id = self.make_run(rows)
        names = []

        def fake_process_row(*args, **kwargs) -> tuple[list[dict], float]:
            names.append(threading.current_thread().name)
            return ([{"row_index": 0, "download_error": "", "extract_error": "",
                      "extract_warning": ""}], 0.0)

        with patch("enrichment.pipeline.process_row", side_effect=fake_process_row):
            _summary, error = run_workers(
                self.pool, None, FakeOpenRouter(), PROMPTS, EXPERT, run_id, 2,
                lookup_enabled=False, redo_changed=False, max_cost=None,
            )

        self.assertIsNone(error)
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertTrue(name.startswith(f"run{run_id}"))


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRowWorkerFactory(RunWorkersTestCase):
    """A run whose row function is built once per worker thread, as a match run needs."""

    def test_row_worker_is_made_once_per_thread(self):
        rows = make_rows(9)
        run_id = self.make_run(rows)
        made = []

        def make_row_worker(month):
            made.append(threading.get_ident())
            return lambda input_row, steps: ([{"row_index": input_row["row_index"]}], 0.0)

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 3,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertEqual(len(made), 3)
        self.assertEqual(len(set(made)), 3)
        self.assertEqual(summary["processed"], 9)

    def test_row_worker_gets_the_row_and_the_steps(self):
        rows = make_rows(1)
        run_id = self.make_run(rows)
        seen = []

        def make_row_worker(month):
            def row_worker(input_row, steps):
                seen.append((input_row, steps))
                return ([{"row_index": input_row["row_index"]}], 0.0)
            return row_worker

        _summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertEqual(len(seen), 1)
        input_row, steps = seen[0]
        self.assertEqual(input_row["Complaint Link"], "https://example.com/2.pdf")
        self.assertEqual(input_row["row_index"], 2)
        self.assertIsInstance(steps, StepRecorder)
        self.assertEqual(self.job_rows(run_id)[0][1], "done")

    def test_row_worker_that_cannot_be_made_does_not_lose_jobs(self):
        rows = make_rows(3)
        run_id = self.make_run(rows)

        def make_row_worker(month):
            raise RuntimeError("cannot build the row worker")

        with self.assertLogs(level="ERROR") as captured:
            summary, error = run_workers(
                self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
                lookup_enabled=False, redo_changed=False, max_cost=None,
                make_row_worker=make_row_worker,
            )

        self.assertIsNone(error)
        self.assertEqual(summary["jobs_left"], 3)
        self.assertEqual([job[1] for job in self.job_rows(run_id)], ["queued", "queued", "queued"])
        self.assertEqual(self.run_status(run_id), "stopped")
        self.assertIn("cannot build the row worker", "\n".join(captured.output))

    def test_one_failed_expert_fails_the_job(self):
        rows = make_rows(1)
        run_id = self.make_run(rows)

        def make_row_worker(month):
            def row_worker(input_row, steps):
                return ([
                    {"row_index": input_row["row_index"], "download_error": "", "extract_error": ""},
                    {"row_index": input_row["row_index"], "download_error": "",
                     "extract_error": "validate: expert_fit is missing"},
                ], 0.0)
            return row_worker

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(self.run_status(run_id), "finished")
        self.assertEqual(self.job_rows(run_id)[0][4], "validate: expert_fit is missing")

    def test_a_crash_after_a_paid_step_counts_what_was_paid(self):
        # Otherwise a bug that crashes after the paid call could spend past the limit, unseen.
        rows = make_rows(3)
        run_id = self.make_run(rows)

        def make_row_worker(month):
            def row_worker(input_row, steps):
                steps.record("read", "ok", now_utc(), 5, 0.3, "")
                steps.record("match", "ok", now_utc(), 5, 0.2, "")
                raise RuntimeError("a bug after the paid calls")
            return row_worker

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=0.9,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(summary["jobs_left"], 1)
        self.assertAlmostEqual(summary["cost_usd"], 1.0)
        self.assertEqual([float(job[3]) for job in self.job_rows(run_id)], [0.5, 0.5, 0.0])

    def test_a_crash_counts_only_its_own_steps(self):
        rows = make_rows(2)
        run_id = self.make_run(rows)

        def make_row_worker(month):
            def row_worker(input_row, steps):
                steps.record("read", "ok", now_utc(), 5, 0.3, "")
                if input_row["row_index"] == 3:
                    raise RuntimeError("a bug")
                return ([{"row_index": input_row["row_index"]}], 0.3)
            return row_worker

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=None,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertAlmostEqual(summary["cost_usd"], 0.6)

    def test_cost_limit_stops_a_match_run(self):
        rows = make_rows(4)
        run_id = self.make_run(rows)

        def make_row_worker(month):
            return lambda input_row, steps: ([{"row_index": input_row["row_index"]}], 0.5)

        summary, error = run_workers(
            self.pool, None, FakeOpenRouter(), None, EXPERT, run_id, 1,
            lookup_enabled=False, redo_changed=False, max_cost=0.5,
            make_row_worker=make_row_worker,
        )

        self.assertIsNone(error)
        self.assertEqual(summary["processed"], 1)
        self.assertEqual(summary["jobs_left"], 3)
        self.assertTrue(summary["stopped_early"])
        self.assertEqual(self.run_status(run_id), "stopped")
