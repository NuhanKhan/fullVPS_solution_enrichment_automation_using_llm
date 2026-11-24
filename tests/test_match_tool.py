import sys
import unittest
from unittest.mock import patch

from match_tool import parse_args, run_ai_eval_command


class TestArguments(unittest.TestCase):

    def parse(self, *arguments: str):
        with patch.object(sys, "argv", ["match_tool.py", *arguments]):
            return parse_args()

    def test_paid_test_needs_a_cost_limit(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            self.parse("ai-eval")

        self.assertNotEqual(raised.exception.code, 0)

    def test_dry_run_needs_no_limit(self):
        self.assertTrue(self.parse("ai-eval", "--dry-run").dry_run)

    def test_limit_and_sample_settings_are_read(self):
        args = self.parse("ai-eval", "--max-cost", "1.5", "--per-expert", "3", "--seed", "7", "--workers", "2")

        self.assertEqual((args.max_cost, args.per_expert, args.seed, args.workers), (1.5, 3, 7, 2))


class TestCommandPassesItsSettings(unittest.TestCase):

    def run_command(self, *arguments: str) -> tuple:
        dry = "--dry-run" in arguments
        result = {"dry_run": dry, "cases": 0, "stored": 0, "to_ask": 0, "estimate": 0.0, "short_experts": {}}
        with patch.object(sys, "argv", ["match_tool.py", "ai-eval", *arguments]):
            args = parse_args()
        with patch("match_tool.check_profiles", return_value=({"expert": "profiles"}, 0)), \
                patch("match_tool.load_match_prompts", return_value=({"system": "s", "user": "u"}, None)), \
                patch("match_tool.get_db_pool"), \
                patch("match_tool.load_answer_key", return_value=(["all cases"], None)), \
                patch("match_tool.sample_cases", return_value=(["sample"], {})) as sample, \
                patch("match_tool.match_version", return_value="version-1") as version, \
                patch("match_tool.get_openrouter_client", return_value="client") as client, \
                patch("match_tool.run_ai_eval", return_value=(result, None)) as run:
            status = run_ai_eval_command(args)
        self.assertEqual(status, 0)
        return (sample, version, client, run)

    def test_sample_limit_and_workers_are_passed_on(self):
        sample, version, _, run = self.run_command("--max-cost", "1.5", "--per-expert", "3", "--seed", "7",
                                                   "--workers", "2")

        self.assertEqual(sample.call_args.args, (["all cases"], 3, 7))
        self.assertEqual(version.call_args.args, ({"system": "s", "user": "u"}, {"expert": "profiles"}))
        self.assertEqual(run.call_args.args[1:], ("client", {"system": "s", "user": "u"}, {"expert": "profiles"},
                                                  ["sample"], "version-1"))
        self.assertEqual(run.call_args.kwargs["max_cost"], 1.5)
        self.assertEqual(run.call_args.kwargs["workers"], 2)
        self.assertFalse(run.call_args.kwargs["dry_run"])

    def test_dry_run_builds_no_client(self):
        _, _, client, run = self.run_command("--dry-run")

        client.assert_not_called()
        self.assertIsNone(run.call_args.args[1])
        self.assertTrue(run.call_args.kwargs["dry_run"])
