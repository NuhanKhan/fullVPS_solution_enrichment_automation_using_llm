import csv
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from enrichment.config import COMPLAINT_LINK_COLUMN
from enrichment.db import apply_schema
from enrichment.match_check import build_check_report
from enrichment.match_check_run import (
    build_report_from_db,
    dry_run_summary,
    load_fit_fields,
    run_check_report,
    run_check_unjudged,
    run_checks,
    write_wrong_pairs,
)
from enrichment.pipeline import load_prompts
from enrichment.store import (
    load_check_pairs,
    load_usable_urls,
    save_check_pairs,
    save_extract,
    save_ocr_text,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, tool_costs, match_checks, matches, job_steps, jobs, runs, ocr_texts, extracts CASCADE"
)

URL_A = "https://example.com/a.pdf"
URL_B = "https://example.com/b.pdf"
EXPERT_A = "expert-a"
EXPERT_B = "expert-b"

PROFILES = {
    EXPERT_A: {
        "specialty": "Forklift safety",
        "group": "engineering",
        "accepts": ["forklift tip-over", "industrial equipment"],
        "rejects": [],
        "draft": True,
    },
    EXPERT_B: {
        "specialty": "Dog behavior",
        "group": "animals_and_sports",
        "accepts": ["dog bites", "animal handling"],
        "rejects": [],
        "draft": True,
    },
}

FIT_FIELDS = {EXPERT_A: "expert_fit", EXPERT_B: "expert_fit"}


def pair(url: str, expert: str, band: str = "strong") -> dict:
    return {
        "url": url,
        "expert": expert,
        "band": band,
        "p0": 0.1,
        "p1": 0.2,
        "p2": 0.7,
    }


def args(**overrides) -> SimpleNamespace:
    base = SimpleNamespace(
        path="prompts/expert_profiles.json",
        per_expert=10,
        seed=1,
        check_seed=1,
        strong=60,
        possible=30,
        below=20,
        per_expert_pairs=4,
        max_cost=1.0,
        workers=1,
        dry_run=False,
    )
    for name, value in overrides.items():
        setattr(base, name, value)
    return base


def empty_report() -> dict:
    return build_check_report([], {}, {})


def extract_entry(expert: str, prompt_version: str, fit: str = "strong_fit") -> dict:
    return {
        "url": URL_A,
        "expert": expert,
        "prompt_version": prompt_version,
        "source": "native",
        "cost": 0.0,
        "email_lookup": False,
        "extract": {"expert_fit": fit, "fit_reason": "fits", "summary": "S", "attorneys": []},
    }


class FakeCompletions:

    def __init__(self):
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        raise AssertionError("a saved answer must not be paid again")


def fake_openrouter() -> SimpleNamespace:
    return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))


class TestLoadFitFields(unittest.TestCase):

    def test_load_fit_fields_reads_each_expert(self):
        with patch("enrichment.match_check_run.load_prompts",
                   side_effect=lambda expert: ({"fit_field": f"{expert}_fit"}, None)):
            fields, error = load_fit_fields({"a": {}, "b": {}})

        self.assertIsNone(error)
        self.assertEqual(fields, {"a": "a_fit", "b": "b_fit"})


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestCheckStore(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_pairs_are_stored_and_loaded(self):
        pairs = [pair(URL_A, EXPERT_A), pair(URL_B, EXPERT_B, "below")]

        saved, error = save_check_pairs(self.pool, pairs, "version-1", 7)
        self.assertIsNone(error)
        self.assertTrue(saved)

        loaded, error = load_check_pairs(self.pool, "version-1", 7)

        self.assertIsNone(error)
        self.assertEqual(loaded, [pair(URL_B, EXPERT_B, "below"), pair(URL_A, EXPERT_A)])

    def test_existing_pair_is_not_replaced(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A, "strong")], "version-1", 7)
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A, "below")], "version-1", 7)

        loaded, error = load_check_pairs(self.pool, "version-1", 7)

        self.assertIsNone(error)
        self.assertEqual(loaded[0]["band"], "strong")

    def test_usable_urls_are_native_or_stored_ocr(self):
        save_extract(self.pool, extract_entry(EXPERT_A, "v1"))
        save_ocr_text(self.pool, URL_B, "text", 0.0)
        save_extract(self.pool, {**extract_entry(EXPERT_B, "v1"), "url": "https://example.com/c.pdf",
                                 "source": "ocr"})

        usable, error = load_usable_urls(self.pool)

        self.assertIsNone(error)
        self.assertEqual(usable, {URL_A, URL_B})


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunChecks(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)

    def tearDown(self):
        self.pool.close()

    def test_lookup_is_off(self):
        pairs = [pair(URL_A, EXPERT_A)]
        with patch("enrichment.match_check_run.load_prompts", return_value=({"x": 1}, None)), \
                patch("enrichment.match_check_run.process_row",
                      return_value=([{"download_error": "", "extract_error": ""}], 0.0)) as process:
            _stats, error = run_checks(self.pool, None, None, pairs, 1, 1.0)

        self.assertIsNone(error)
        self.assertFalse(process.call_args.kwargs["lookup_enabled"])

    def test_lookup_is_off_and_redo_is_off(self):
        pairs = [pair(URL_A, EXPERT_A)]
        with patch("enrichment.match_check_run.load_prompts", return_value=({"x": 1}, None)), \
                patch("enrichment.match_check_run.process_row",
                      return_value=([{"download_error": "", "extract_error": ""}], 0.0)) as process:
            stats, error = run_checks(self.pool, None, None, pairs, 1, 1.0)

        self.assertIsNone(error)
        self.assertEqual(stats["asked"], 1)
        self.assertEqual(process.call_args.args[5],
                         {"row_index": 1, COMPLAINT_LINK_COLUMN: URL_A})
        self.assertFalse(process.call_args.kwargs["lookup_enabled"])
        self.assertFalse(process.call_args.kwargs["redo_changed"])

    def test_workers_is_used(self):
        pairs = [pair(URL_A, EXPERT_A)]
        with patch("enrichment.match_check_run.ThreadPoolExecutor",
                   wraps=ThreadPoolExecutor) as executor, \
                patch("enrichment.match_check_run.load_prompts", return_value=({"x": 1}, None)), \
                patch("enrichment.match_check_run.process_row",
                      return_value=([{"download_error": "", "extract_error": ""}], 0.0)):
            run_checks(self.pool, None, None, pairs, 3, 1.0)

        self.assertEqual(executor.call_args.kwargs["max_workers"], 3)

    def test_expert_prompt_is_the_one_of_the_pair(self):
        pairs = [pair(URL_A, EXPERT_A), pair(URL_B, EXPERT_B)]
        prompts = {EXPERT_A: {"expert": "a"}, EXPERT_B: {"expert": "b"}}
        seen = []

        def load(expert):
            return prompts[expert], None

        def process(_pool, _mistral, _openrouter, prompt, expert, _row, **_kwargs):
            seen.append((expert, prompt))
            return [{"download_error": "", "extract_error": ""}], 0.0

        with patch("enrichment.match_check_run.load_prompts", side_effect=load), \
                patch("enrichment.match_check_run.process_row", side_effect=process):
            _stats, error = run_checks(self.pool, None, None, pairs, 1, 1.0)

        self.assertIsNone(error)
        self.assertEqual(sorted(seen), [(EXPERT_A, prompts[EXPERT_A]), (EXPERT_B, prompts[EXPERT_B])])

    def test_limit_stops_new_pairs(self):
        pairs = [pair(f"https://example.com/{index}.pdf", EXPERT_A) for index in range(10)]

        with patch("enrichment.match_check_run.load_prompts", return_value=({"x": 1}, None)), \
                patch("enrichment.match_check_run.process_row",
                      return_value=([{"download_error": "", "extract_error": ""}], 0.01)):
            stats, error = run_checks(self.pool, None, None, pairs, 1, 0.015)

        self.assertIsNone(error)
        self.assertLess(stats["asked"], 10)
        self.assertTrue(stats["stopped_early"])

    def test_sheet_runs_and_jobs_are_untouched(self):
        pairs = [pair(URL_A, EXPERT_A)]
        with patch("enrichment.match_check_run.load_prompts", return_value=({"x": 1}, None)), \
                patch("enrichment.match_check_run.process_row",
                      return_value=([{"download_error": "", "extract_error": ""}], 0.0)):
            run_checks(self.pool, None, None, pairs, 1, 1.0)

        with self.pool.connection() as conn:
            runs = conn.execute("SELECT count(*) FROM runs").fetchone()[0]
            jobs = conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
        self.assertEqual((runs, jobs), (0, 0))

    def test_saved_answer_is_not_paid_again(self):
        real_expert = "al_vangura_motor_vehicle"
        prompts, error = load_prompts(real_expert)
        self.assertIsNone(error)
        save_extract(self.pool, extract_entry(real_expert, prompts["expert_version"]))
        client = fake_openrouter()

        stats, error = run_checks(self.pool, None, client, [pair(URL_A, real_expert)], 1, 1.0)

        self.assertIsNone(error)
        self.assertEqual(stats["asked"], 1)
        self.assertEqual(stats["cost"], 0.0)
        self.assertEqual(client.chat.completions.calls, [])

    def test_dry_run_summary_counts_the_plan(self):
        plan = {"unusable_urls": 2, "cannot_check": {EXPERT_A: 3}, "judged_pairs": 4}

        summary, error = dry_run_summary(self.pool, [], FIT_FIELDS, plan)

        self.assertIsNone(error)
        self.assertEqual(summary["unusable_urls"], 2)
        self.assertEqual(summary["cannot_check"], {EXPERT_A: 3})
        self.assertEqual(summary["judged_pairs"], 4)

    def test_failed_pair_is_reported_as_failed(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A)], "version-1", 1)

        report, error = build_report_from_db(self.pool, [pair(URL_A, EXPERT_A)])

        self.assertIsNone(error)
        self.assertEqual(report["bands"]["strong"]["outcomes"]["failed"], 1)

    def test_report_uses_the_scales_from_the_file(self):
        save_extract(self.pool, {
            **extract_entry(EXPERT_A, "v1"),
            "extract": {"fit_level": "strong", "fit_reason": "fits", "summary": "S",
                        "attorneys": []},
        })
        scales = {
            EXPERT_A: {
                "field": "fit_level",
                "strong_fit": ["strong"],
                "possible_fit": ["possible"],
                "not_fit": ["no"],
            },
        }

        with patch("enrichment.match_check_run.load_scales", return_value=(scales, None)):
            report, error = build_report_from_db(self.pool, [pair(URL_A, EXPERT_A)])

        self.assertIsNone(error)
        self.assertEqual(report["bands"]["strong"]["outcomes"]["strong_fit"], 1)

    def test_report_counts_per_band_and_expert(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A)], "version-1", 1)
        save_extract(self.pool, extract_entry(EXPERT_A, "v1", "not_fit"))

        report, error = build_report_from_db(self.pool, [pair(URL_A, EXPERT_A)])

        self.assertIsNone(error)
        self.assertEqual(report["bands"]["strong"]["outcomes"]["not_fit"], 1)
        self.assertEqual(report["per_band_expert"]["strong"][EXPERT_A]["not_fit"], 1)

    def test_wrong_file_has_a_header_and_only_wrong_pairs(self):
        report = {
            "wrong": [{
                "case": "abc123",
                "expert": EXPERT_A,
                "band": "strong",
                "p0": 0.1,
                "p1": 0.2,
                "p2": 0.7,
                "judged_fit": "not_fit",
                "fit_reason": "no",
                "summary": "S",
            }],
        }
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "wrong.csv")
            count, error = write_wrong_pairs(path, report["wrong"])
            with open(path, encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))

        self.assertIsNone(error)
        self.assertEqual(count, 1)
        self.assertEqual(rows[0], ["case", "expert", "band", "p0", "p1", "p2",
                                   "judged_fit", "fit_reason", "summary"])
        self.assertEqual(rows[1][0], "abc123")
        self.assertEqual(rows[1][1], EXPERT_A)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestCheckCommand(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        apply_schema(self.pool)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.wrong_path = os.path.join(folder.name, "wrong.csv")
        patcher = patch("enrichment.match_check_run.MATCH_CHECK_WRONG_PATH", self.wrong_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def run_command(self, command_args, plan=None, stored=None, run_side_effect=None,
                    real_store=False, report=None, real_write=False):
        plan = plan or {
            "pairs": [pair(URL_A, EXPERT_A)],
            "unusable_urls": 0,
            "cannot_check": {},
            "judged_pairs": 0,
            "per_band_expert": {"strong": {EXPERT_A: 1}, "possible": {}, "below": {}},
        }
        stored = stored or []
        report = report or empty_report()
        run_result = ({"asked": 1, "failed": 0, "cost": 0.0, "stopped_early": False,
                       "errors": []}, None)
        if real_write:
            write_patch = patch("enrichment.match_check_run.write_wrong_pairs",
                                side_effect=write_wrong_pairs)
        else:
            write_patch = patch("enrichment.match_check_run.write_wrong_pairs",
                                return_value=(0, None))
        if real_store:
            load_patch = patch("enrichment.match_check_run.load_check_pairs",
                               side_effect=load_check_pairs)
            save_patch = patch("enrichment.match_check_run.save_check_pairs",
                               side_effect=save_check_pairs)
        else:
            load_patch = patch("enrichment.match_check_run.load_check_pairs",
                               return_value=(stored, None))
            save_patch = patch("enrichment.match_check_run.save_check_pairs",
                               return_value=(True, None))

        with patch("enrichment.match_check_run.load_jev_question",
                   return_value=({"instructions": "q", "levels": ["0", "1", "2"]}, None)), \
                patch("enrichment.match_check_run.jev_version", return_value="version-1"), \
                patch("enrichment.match_check_run.load_answer_key", return_value=([], None)), \
                patch("enrichment.match_check_run.sample_cases",
                      return_value=([{"url": URL_A, "judged": {}}], {})) as sample_call, \
                patch("enrichment.match_check_run.load_jev_entries", return_value=({}, None)), \
                patch("enrichment.match_check_run.load_usable_urls", return_value=({URL_A}, None)), \
                patch("enrichment.match_check_run.load_fit_fields", return_value=(FIT_FIELDS, None)), \
                patch("enrichment.match_check_run.plan_pairs", return_value=plan) as plan_call, \
                load_patch as load_call, \
                save_patch as save_call, \
                patch("enrichment.match_check_run.run_checks",
                      side_effect=run_side_effect,
                      return_value=run_result) as run_call, \
                patch("enrichment.match_check_run.build_report_from_db",
                      return_value=(report, None)), \
                write_patch:
            status = run_check_unjudged(self.pool, None, None, PROFILES, command_args)
        return status, plan_call, load_call, save_call, run_call, sample_call

    def test_dry_run_calls_and_stores_nothing(self):
        status, _plan, _load, save_call, run_call, _sample = self.run_command(args(dry_run=True))

        self.assertEqual(status, 0)
        run_call.assert_not_called()
        save_call.assert_not_called()

    def test_pairs_are_stored_before_the_first_call(self):
        command_args = args()
        stored_at_call = []

        def run_checks_side_effect(*_args, **_kwargs):
            stored_at_call.append(load_check_pairs(self.pool, "version-1", 1)[0])
            return ({"asked": 1, "failed": 0, "cost": 0.0, "stopped_early": False,
                     "errors": []}, None)

        status, _plan, _load, _save, _run, _sample = self.run_command(
            command_args, run_side_effect=run_checks_side_effect, real_store=True,
        )

        self.assertEqual(status, 0)
        self.assertEqual(len(stored_at_call[0]), 1)

    def test_stopped_check_continues_with_the_same_pairs(self):
        first = [pair(URL_A, EXPERT_A)]
        grown = [pair(URL_B, EXPERT_B)]
        command_args = args()
        seen = []

        def run_checks_side_effect(*_args, **_kwargs):
            seen.append(load_check_pairs(self.pool, "version-1", 1)[0])
            return ({"asked": 1, "failed": 0, "cost": 0.0, "stopped_early": True,
                     "errors": []}, None)

        self.run_command(command_args, plan={"pairs": first, "unusable_urls": 0,
                                             "cannot_check": {}, "judged_pairs": 0,
                                             "per_band_expert": {}},
                         run_side_effect=run_checks_side_effect, real_store=True)
        self.run_command(command_args, plan={"pairs": grown, "unusable_urls": 0,
                                             "cannot_check": {}, "judged_pairs": 0,
                                             "per_band_expert": {}},
                         run_side_effect=run_checks_side_effect, real_store=True)

        self.assertEqual(seen[0], first)
        self.assertEqual(seen[1], first)

    def test_every_option_is_passed_on(self):
        command_args = args(per_expert=3, seed=7, check_seed=9, strong=11, possible=12,
                            below=13, per_expert_pairs=2, workers=4, max_cost=1.5)
        status, plan_call, load_call, save_call, run_call, sample_call = self.run_command(command_args)

        self.assertEqual(status, 0)
        self.assertEqual(sample_call.call_args.args, ([], 3, 7))
        settings = plan_call.call_args.args[3]
        self.assertEqual(settings["seed"], 9)
        self.assertEqual(settings["per_expert"], 2)
        self.assertEqual(settings["totals"], {"strong": 11, "possible": 12, "below": 13})
        self.assertEqual(settings["fit_fields"], FIT_FIELDS)
        self.assertEqual(load_call.call_args.args, (self.pool, "version-1", 9))
        self.assertEqual(save_call.call_args.args,
                         (self.pool, [pair(URL_A, EXPERT_A)], "version-1", 9))
        self.assertEqual(run_call.call_args.args[4:], (4, 1.5))

    def test_report_again_is_free(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A)], "version-1", 1)
        save_extract(self.pool, extract_entry(EXPERT_A, "v1"))

        with patch("enrichment.match_check_run.jev_version", return_value="version-1"), \
                patch("enrichment.match_check_run.process_row") as process:
            status = run_check_report(self.pool, PROFILES, args())

        self.assertEqual(status, 0)
        process.assert_not_called()

    def test_report_writes_the_wrong_rows(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A)], "version-1", 1)
        save_extract(self.pool, extract_entry(EXPERT_A, "v1", "not_fit"))

        with patch("enrichment.match_check_run.jev_version", return_value="version-1"):
            status = run_check_report(self.pool, PROFILES, args())

        with open(self.wrong_path, encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))

        self.assertEqual(status, 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], EXPERT_A)

    def test_run_writes_the_wrong_rows(self):
        report = build_check_report(
            [pair(URL_A, EXPERT_A)],
            {(URL_A, EXPERT_A): {"expert_fit": "not_fit", "fit_reason": "no", "summary": "S"}},
            {},
        )

        status, _plan, _load, _save, _run, _sample = self.run_command(
            args(), report=report, real_write=True,
        )

        with open(self.wrong_path, encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))

        self.assertEqual(status, 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], EXPERT_A)

    def test_report_logs_the_seeds(self):
        save_check_pairs(self.pool, [pair(URL_A, EXPERT_A)], "version-1", 9)

        with patch("enrichment.match_check_run.jev_version", return_value="version-1"), \
                self.assertLogs(level="INFO") as logs:
            status = run_check_report(self.pool, PROFILES, args(seed=7, check_seed=9))

        self.assertEqual(status, 0)
        self.assertIn("sample seed 7, check seed 9", "\n".join(logs.output))

    def test_log_holds_no_summary_and_no_url(self):
        save_check_pairs(self.pool, [pair("https://example.com/SECRET_URL.pdf", EXPERT_A)],
                         "version-1", 1)
        save_extract(self.pool, {**extract_entry(EXPERT_A, "v1"),
                                 "url": "https://example.com/SECRET_URL.pdf",
                                 "extract": {"expert_fit": "not_fit", "fit_reason": "SECRET_REASON",
                                             "summary": "SECRET_SUMMARY", "attorneys": []}})

        with patch("enrichment.match_check_run.jev_version", return_value="version-1"), \
                self.assertLogs(level="INFO") as logs:
            status = run_check_report(self.pool, PROFILES, args())

        self.assertEqual(status, 0)
        joined = "\n".join(logs.output)
        self.assertNotIn("SECRET_URL", joined)
        self.assertNotIn("SECRET_SUMMARY", joined)
        self.assertNotIn("SECRET_REASON", joined)


if __name__ == "__main__":
    unittest.main()
