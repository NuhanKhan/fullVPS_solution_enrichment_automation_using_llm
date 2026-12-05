import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from enrichment.config import JEV_FIT_THRESHOLD, JEV_MAX_MATCHES, JEV_STRONG_THRESHOLD
from match_tool import (
    build_engine,
    parse_args,
    run_ai_eval_command,
    run_check_report_command,
    run_check_unjudged_command,
    run_compare_command,
    run_compare_summaries_command,
    run_read_command,
    run_thresholds_command,
)

PROFILES = {
    "expert": {
        "specialty": "Forklift safety",
        "group": "engineering",
        "accepts": ["forklift tip-over"],
        "rejects": [],
        "draft": True,
    },
}


class TestArguments(unittest.TestCase):

    def parse(self, *arguments: str):
        with patch.object(sys, "argv", ["match_tool.py", *arguments]):
            return parse_args()

    def test_paid_test_needs_a_cost_limit(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("ai-eval")

        self.assertNotEqual(raised.exception.code, 0)

    def test_paid_run_needs_a_limit_for_both_engines(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("ai-eval", "--engine", "jev")

        self.assertNotEqual(raised.exception.code, 0)

    def test_dry_run_needs_no_limit(self):
        self.assertTrue(self.parse("ai-eval", "--dry-run").dry_run)

    def test_limit_and_sample_settings_are_read(self):
        args = self.parse("ai-eval", "--max-cost", "1.5", "--per-expert", "3", "--seed", "7", "--workers", "2")

        self.assertEqual((args.max_cost, args.per_expert, args.seed, args.workers), (1.5, 3, 7, 2))
        self.assertEqual(args.engine, "deepseek")

    def test_jev_engine_is_read(self):
        self.assertEqual(self.parse("ai-eval", "--dry-run", "--engine", "jev").engine, "jev")

    def test_compare_and_thresholds_read_their_sample(self):
        compare = self.parse("compare", "--per-expert", "3", "--seed", "7")
        thresholds = self.parse("thresholds", "--per-expert", "4", "--seed", "9")

        self.assertEqual((compare.command, compare.per_expert, compare.seed), ("compare", 3, 7))
        self.assertEqual((thresholds.command, thresholds.per_expert, thresholds.seed), ("thresholds", 4, 9))


class TestCommandPassesItsSettings(unittest.TestCase):

    def run_command(self, *arguments: str) -> tuple:
        dry = "--dry-run" in arguments
        # The two shapes run_ai_eval really returns: a real run has no "dry_run" key
        result = {"ai": {}, "baseline": {}, "stats": {}, "report": "r"}
        if dry:
            result = {"dry_run": True, "cases": 0, "stored": 0, "to_ask": 0, "estimate": 0.0, "short_experts": {}}
        with patch.object(sys, "argv", ["match_tool.py", "ai-eval", *arguments]):
            args = parse_args()
        with patch("match_tool.check_profiles", return_value=({"expert": "profiles"}, 0)), \
                patch("match_tool.build_engine", return_value=("engine-1", None)) as build, \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.load_answer_key", return_value=(["all cases"], None)), \
                patch("match_tool.sample_cases", return_value=(["sample"], {})) as sample, \
                patch("match_tool.run_ai_eval", return_value=(result, None)) as run:
            status = run_ai_eval_command(args)
        self.assertEqual(status, 0)
        return (args, build, sample, run)

    def test_sample_limit_and_workers_are_passed_on(self):
        args, build, sample, run = self.run_command(
            "--max-cost", "1.5", "--per-expert", "3", "--seed", "7", "--workers", "2",
        )

        self.assertEqual(sample.call_args.args, (["all cases"], 3, 7))
        self.assertIs(build.call_args.args[0], args)
        self.assertEqual(build.call_args.args[1], {"expert": "profiles"})
        self.assertEqual(run.call_args.args[1:], ("engine-1", {"expert": "profiles"}, ["sample"]))
        self.assertEqual(run.call_args.kwargs["max_cost"], 1.5)
        self.assertEqual(run.call_args.kwargs["workers"], 2)
        self.assertFalse(run.call_args.kwargs["dry_run"])

    def test_engine_is_passed_to_the_run(self):
        args, _build, _sample, run = self.run_command("--dry-run", "--engine", "jev")

        self.assertEqual(args.engine, "jev")
        self.assertEqual(run.call_args.args[1], "engine-1")

    def test_dry_run_builds_no_client(self):
        args = SimpleNamespace(dry_run=True, engine="deepseek")

        with patch("match_tool.load_match_prompts", return_value=({"system": "s", "user": "u"}, None)), \
                patch("match_tool.get_openrouter_client") as client:
            engine, error = build_engine(args, PROFILES)

        self.assertIsNone(error)
        client.assert_not_called()
        self.assertIsNone(engine.client)

    def test_jev_dry_run_builds_no_session(self):
        args = SimpleNamespace(dry_run=True, engine="jev")

        with patch("match_tool.load_jev_question", return_value=({"instructions": "Field: {{specialty}}\nAccepts: {{accepts}}\nRejects: {{rejects}}", "levels": ["0", "1", "2"]}, None)), \
                patch("match_tool.get_decisions_session") as session:
            engine, error = build_engine(args, PROFILES)

        self.assertIsNone(error)
        session.assert_not_called()
        self.assertIsNone(engine.session)


class TestFreeCommandsPassTheirSettings(unittest.TestCase):

    def run_free(self, command: str, function, *arguments: str) -> dict:
        question = {"instructions": "q", "levels": ["0", "1", "2"]}
        table = {"cases": 0, "even_cases": 0, "odd_cases": 0, "rows": []}
        with patch.object(sys, "argv", ["match_tool.py", command, *arguments]):
            args = parse_args()
        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.load_match_prompts", return_value=({"system": "s", "user": "u"}, None)), \
                patch("match_tool.load_jev_question", return_value=(question, None)), \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.load_answer_key", return_value=(["all cases"], None)), \
                patch("match_tool.sample_cases", return_value=(["sample"], {})) as sample, \
                patch("match_tool.match_version", return_value="deepseek-version"), \
                patch("match_tool.jev_version", return_value="jev-version"), \
                patch("match_tool.get_openrouter_client") as client, \
                patch("match_tool.get_decisions_session") as session, \
                patch("match_tool.compare_engines", return_value=({"report": "r", "cases": 0}, None)) as compare, \
                patch("match_tool.load_jev_entries", return_value=({}, None)) as entries, \
                patch("match_tool.threshold_table", return_value=table) as build_table:
            self.assertEqual(function(args), 0)
        client.assert_not_called()
        session.assert_not_called()
        return {"sample": sample, "compare": compare, "entries": entries, "table": build_table}

    def test_compare_passes_the_sample_versions_and_thresholds(self):
        calls = self.run_free("compare", run_compare_command, "--per-expert", "3", "--seed", "7")

        self.assertEqual(calls["sample"].call_args.args, (["all cases"], 3, 7))
        self.assertEqual(calls["compare"].call_args.args[1:], (
            ["sample"], "deepseek-version", "jev-version", PROFILES,
            JEV_FIT_THRESHOLD, JEV_STRONG_THRESHOLD, JEV_MAX_MATCHES,
        ))

    def test_thresholds_passes_the_sample_and_the_version(self):
        calls = self.run_free("thresholds", run_thresholds_command, "--per-expert", "4", "--seed", "9")

        self.assertEqual(calls["sample"].call_args.args, (["all cases"], 4, 9))
        self.assertEqual(calls["entries"].call_args.args[1:], (["sample"], "jev-version"))
        self.assertEqual(calls["table"].call_args.args, (["sample"], {}, JEV_MAX_MATCHES))


class TestCheckCommands(unittest.TestCase):

    def parse(self, *arguments: str):
        with patch.object(sys, "argv", ["match_tool.py", *arguments]):
            return parse_args()

    def test_paid_check_needs_a_limit(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("check-unjudged")

        self.assertNotEqual(raised.exception.code, 0)

    def test_check_dry_run_needs_no_limit(self):
        self.assertTrue(self.parse("check-unjudged", "--dry-run").dry_run)

    def test_check_options_are_read(self):
        args = self.parse(
            "check-unjudged", "--per-expert", "3", "--seed", "7", "--check-seed", "9",
            "--strong", "11", "--possible", "12", "--below", "13",
            "--per-expert-pairs", "2", "--max-cost", "1.5", "--workers", "4", "--dry-run",
        )

        self.assertEqual((args.per_expert, args.seed, args.check_seed), (3, 7, 9))
        self.assertEqual((args.strong, args.possible, args.below), (11, 12, 13))
        self.assertEqual((args.per_expert_pairs, args.max_cost, args.workers), (2, 1.5, 4))
        self.assertTrue(args.dry_run)

    def test_check_report_options_are_read(self):
        args = self.parse("check-report", "--seed", "7", "--check-seed", "9")

        self.assertEqual((args.command, args.seed, args.check_seed), ("check-report", 7, 9))

    def test_check_dry_run_builds_no_client(self):
        args = SimpleNamespace(dry_run=True, path="profiles.json")
        with patch("match_tool.check_profiles", return_value=({"expert": "p"}, 0)) as profiles, \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.get_ocr_client") as mistral, \
                patch("match_tool.get_openrouter_client") as openrouter, \
                patch("match_tool.run_check_unjudged", return_value=0) as run:
            status = run_check_unjudged_command(args)

        self.assertEqual(status, 0)
        self.assertEqual(profiles.call_args.args, ("profiles.json",))
        mistral.assert_not_called()
        openrouter.assert_not_called()
        self.assertIsNone(run.call_args.args[1])
        self.assertIsNone(run.call_args.args[2])

    def test_check_run_gets_both_clients(self):
        args = SimpleNamespace(path="p", dry_run=False)
        with patch("match_tool.check_profiles", return_value=({"expert": "p"}, 0)), \
                patch("match_tool.get_db_pool", return_value=SimpleNamespace(close=lambda: None)) as pool, \
                patch("match_tool.get_ocr_client", return_value="mistral"), \
                patch("match_tool.get_openrouter_client", return_value="openrouter"), \
                patch("match_tool.run_check_unjudged", return_value=0) as run:
            self.assertEqual(run_check_unjudged_command(args), 0)

        self.assertEqual(run.call_args.args, (pool.return_value, "mistral", "openrouter", {"expert": "p"}, args))

    def test_check_report_builds_no_client(self):
        args = SimpleNamespace(path="profiles.json")
        with patch("match_tool.check_profiles", return_value=({"expert": "p"}, 0)), \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.get_ocr_client") as mistral, \
                patch("match_tool.get_openrouter_client") as openrouter, \
                patch("match_tool.run_check_report", return_value=0) as run:
            status = run_check_report_command(args)

        self.assertEqual(status, 0)
        mistral.assert_not_called()
        openrouter.assert_not_called()
        self.assertEqual(run.call_args.args[1], {"expert": "p"})


class TestOcrHealthAndBackend(unittest.TestCase):

    def test_check_unjudged_stops_before_the_database_when_the_local_health_check_fails(self):
        args = SimpleNamespace(path="p", dry_run=False)

        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.OCR_BACKEND", "local"), \
                patch("match_tool.check_health", return_value="service is not ready"), \
                patch("match_tool.get_db_pool") as pool, \
                patch("match_tool.run_check_unjudged") as run:
            status = run_check_unjudged_command(args)

        self.assertEqual(status, 1)
        pool.assert_not_called()
        run.assert_not_called()

    def test_read_stops_before_the_database_when_the_local_health_check_fails(self):
        args = SimpleNamespace(path="p", dry_run=False)

        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.OCR_BACKEND", "local"), \
                patch("match_tool.check_health", return_value="service is not ready"), \
                patch("match_tool.get_db_pool") as pool, \
                patch("match_tool.run_read") as run:
            status = run_read_command(args)

        self.assertEqual(status, 1)
        pool.assert_not_called()
        run.assert_not_called()

    def test_dry_runs_make_no_health_check_with_the_local_backend(self):
        for function in (run_check_unjudged_command, run_read_command):
            with self.subTest(command=function.__name__):
                args = SimpleNamespace(path="p", dry_run=True)
                with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                        patch("match_tool.OCR_BACKEND", "local"), \
                        patch("match_tool.check_health") as health, \
                        patch("match_tool.get_db_pool", return_value=SimpleNamespace(close=lambda: None)), \
                        patch("match_tool.run_check_unjudged", return_value=0), \
                        patch("match_tool.run_read", return_value=0):
                    self.assertEqual(function(args), 0)

                health.assert_not_called()

    def test_check_unjudged_builds_the_configured_ocr_client(self):
        args = SimpleNamespace(path="p", dry_run=False)

        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.OCR_BACKEND", "local"), \
                patch("match_tool.check_health", return_value=None), \
                patch("match_tool.get_db_pool", return_value=SimpleNamespace(close=lambda: None)), \
                patch("match_tool.get_ocr_client", return_value="local-client") as client, \
                patch("match_tool.get_openrouter_client", return_value=None), \
                patch("match_tool.run_check_unjudged", return_value=0):
            self.assertEqual(run_check_unjudged_command(args), 0)

        client.assert_called_with("local")

    def test_read_builds_the_configured_ocr_client(self):
        args = SimpleNamespace(path="p", dry_run=False)

        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.OCR_BACKEND", "local"), \
                patch("match_tool.check_health", return_value=None), \
                patch("match_tool.get_db_pool", return_value=SimpleNamespace(close=lambda: None)), \
                patch("match_tool.get_ocr_client", return_value="local-client") as client, \
                patch("match_tool.get_openrouter_client", return_value=None), \
                patch("match_tool.run_read", return_value=0):
            self.assertEqual(run_read_command(args), 0)

        client.assert_called_with("local")


class TestJevEngineIsBuiltFromTheSettings(unittest.TestCase):

    def test_key_model_thresholds_and_limit(self):
        args = SimpleNamespace(dry_run=False, engine="jev")
        with patch("match_tool.OPENROUTER_API_KEY", "key-1"), patch("match_tool.JEV_FIT_THRESHOLD", 0.21), \
                patch("match_tool.JEV_STRONG_THRESHOLD", 0.83), patch("match_tool.JEV_MAX_MATCHES", 4), \
                patch("match_tool.JEV_MODEL", "typesafe/test"):
            engine, error = build_engine(args, PROFILES)

        self.assertIsNone(error)
        self.assertEqual((engine.api_key, engine.model), ("key-1", "typesafe/test"))
        self.assertEqual((engine.fit_threshold, engine.strong_threshold, engine.max_matches), (0.21, 0.83, 4))


class TestReadAndCompareSummariesCommands(unittest.TestCase):

    def parse(self, *arguments: str):
        with patch.object(sys, "argv", ["match_tool.py", *arguments]):
            return parse_args()

    def test_paid_read_needs_a_limit(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("read")

        self.assertNotEqual(raised.exception.code, 0)

    def test_read_dry_run_needs_no_limit(self):
        self.assertTrue(self.parse("read", "--dry-run").dry_run)

    def test_read_options_are_read(self):
        args = self.parse(
            "read", "--per-expert", "3", "--seed", "7", "--limit", "9",
            "--max-cost", "1.5", "--workers", "2",
        )

        self.assertEqual((args.per_expert, args.seed, args.limit), (3, 7, 9))
        self.assertEqual((args.max_cost, args.workers), (1.5, 2))

    def test_compare_summaries_options_are_read(self):
        args = self.parse("compare-summaries", "--per-expert", "3", "--seed", "7")

        self.assertEqual((args.command, args.per_expert, args.seed), ("compare-summaries", 3, 7))

    def test_reader_summary_needs_the_jev_engine(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("ai-eval", "--dry-run", "--engine", "deepseek", "--summary", "reader")

        self.assertNotEqual(raised.exception.code, 0)

    def test_reader_summary_is_read(self):
        args = self.parse("ai-eval", "--dry-run", "--engine", "jev", "--summary", "reader")

        self.assertEqual(args.summary, "reader")

    def test_summary_defaults_to_expert(self):
        self.assertEqual(self.parse("ai-eval", "--dry-run").summary, "expert")

    def test_read_dry_run_builds_no_client(self):
        args = SimpleNamespace(path="profiles.json", dry_run=True)
        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.get_ocr_client") as mistral, \
                patch("match_tool.get_openrouter_client") as openrouter, \
                patch("match_tool.run_read", return_value=0) as run:
            status = run_read_command(args)

        self.assertEqual(status, 0)
        mistral.assert_not_called()
        openrouter.assert_not_called()
        self.assertIsNone(run.call_args.args[1])
        self.assertIsNone(run.call_args.args[2])

    def test_read_run_gets_both_clients(self):
        args = SimpleNamespace(path="p", dry_run=False)
        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.get_db_pool", return_value=SimpleNamespace(close=lambda: None)) as pool, \
                patch("match_tool.get_ocr_client", return_value="mistral"), \
                patch("match_tool.get_openrouter_client", return_value="openrouter"), \
                patch("match_tool.run_read", return_value=0) as run:
            self.assertEqual(run_read_command(args), 0)

        self.assertEqual(run.call_args.args,
                         (pool.return_value, "mistral", "openrouter", PROFILES, args))

    def test_compare_summaries_builds_no_client(self):
        args = SimpleNamespace(path="p", per_expert=10, seed=1)
        with patch("match_tool.check_profiles", return_value=(PROFILES, 0)), \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.get_openrouter_client") as client, \
                patch("match_tool.get_decisions_session") as session, \
                patch("match_tool.run_compare_summaries", return_value=0) as run:
            status = run_compare_summaries_command(args)

        self.assertEqual(status, 0)
        client.assert_not_called()
        session.assert_not_called()
        self.assertEqual(run.call_args.args[1], PROFILES)


if __name__ == "__main__":
    unittest.main()
