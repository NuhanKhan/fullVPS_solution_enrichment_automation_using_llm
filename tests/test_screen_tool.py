import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import screen_tool
from enrichment.screening_sample import KINDS

LINK = "https://docs.google.com/spreadsheets/d/sheet-1/edit"
HEADER = ["Radar Link", "Complaint Link", "Case Name", "Case Type", "Summary", "Claims",
          "Nature of Suit", "Practice Area", "Industry"]
VALUES = [HEADER, ["https://radar.example.com/1", "", "Case 1", "Employment", "", "Wage", "", "", ""]]
PROMPTS = {"system": "S", "category": "C", "version": "v1"}


def args(*words):
    with patch("sys.argv", ["screen_tool.py", *words]):
        return screen_tool.parse_args()


class TestArgs(unittest.TestCase):

    def test_paid_run_needs_a_cost_limit(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            args("run", "--link", LINK, "--category", "employment_wages")

        self.assertTrue(args("run", "--link", LINK, "--category", "employment_wages", "--dry-run").dry_run)

    def test_cost_limit_must_be_above_zero(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), patch("sys.stderr"), self.assertRaises(SystemExit):
                args("run", "--link", LINK, "--category", "employment_wages", "--max-cost", value)


    def test_all_cannot_be_mixed_with_a_sample_size_or_kinds(self):
        for extra in (("--per-kind", "4"), ("--kinds", "other")):
            with self.subTest(extra=extra), patch("sys.stderr"), self.assertRaises(SystemExit):
                args("run", "--link", LINK, "--category", "employment_wages", "--dry-run", "--all", *extra)

        self.assertTrue(args("run", "--link", LINK, "--category", "employment_wages", "--dry-run", "--all").all)

    def test_unknown_or_empty_kind_is_refused(self):
        for value in ("termination,nothing", "", ","):
            with self.subTest(value=value), patch("sys.stderr"), self.assertRaises(SystemExit):
                args("run", "--link", LINK, "--category", "employment_wages", "--dry-run", "--kinds", value)


class TestRunCommand(unittest.TestCase):

    def run_command(self, *extra, values=VALUES, month_error=None, sample=("--per-kind", "2")):
        parsed = args("run", "--link", LINK, "--category", "employment_wages", *sample, *extra)
        stats = {"rows": 1, "asked": 1, "stored": 0, "held": 0, "failures": 0, "cost": 0.002,
                 "stopped_early": False, "stopped_by": None, "errors": []}
        plan = {"rows": 1, "stored": 0, "to_ask": 1, "estimate": 0.002}
        self.run = MagicMock(return_value=(stats, None))
        self.plan = MagicMock(return_value=(plan, None))
        self.client = MagicMock(return_value="client")
        self.check = MagicMock(return_value=({} if month_error is None else None, month_error))
        with patch.multiple(
            screen_tool, get_db_pool=MagicMock(), get_service=MagicMock(return_value="service"),
            get_tabs=MagicMock(return_value=([{"title": "Final", "sheetId": 5}], None)),
            get_sheet_values=MagicMock(return_value=(values, None)),
            load_screening_prompts=MagicMock(return_value=(PROMPTS, None)),
            check_month=self.check, plan_screening=self.plan,
            run_screening=self.run, get_openrouter_client=self.client,
        ):
            return screen_tool.run_command(parsed)

    def test_dry_run_builds_no_client_and_calls_nothing(self):
        self.assertEqual(self.run_command("--dry-run"), 0)

        self.client.assert_not_called()
        self.run.assert_not_called()
        self.assertFalse(self.check.call_args.kwargs["expire_holds"])

    def test_paid_run_passes_the_sample_and_the_limits(self):
        self.assertEqual(self.run_command("--max-cost", "0.5", "--workers", "3"), 0)

        _pool, client, prompts, category, rows, workers, max_cost = self.run.call_args.args
        self.assertEqual((client, prompts, category, workers, max_cost),
                         ("client", PROMPTS, "employment_wages", 3, 0.5))
        self.assertEqual([(row["Case Name"], row["kind"], row["row_index"]) for row in rows], [("Case 1", "thin", 2)])

    def test_retry_held_reaches_the_plan_and_the_run(self):
        self.assertEqual(self.run_command("--max-cost", "0.5", "--retry-held"), 0)

        self.assertIs(self.plan.call_args.kwargs["retry_held"], True)
        self.assertIs(self.run.call_args.kwargs["retry_held"], True)

    def test_held_answers_stay_stored_unless_retry_held_is_given(self):
        self.run_command("--max-cost", "0.5")

        self.assertIs(self.plan.call_args.kwargs["retry_held"], False)
        self.assertIs(self.run.call_args.kwargs["retry_held"], False)

    def test_sample_size_and_seed_reach_the_sample(self):
        with patch.object(screen_tool, "pick_sample", return_value=[]) as pick:
            self.run_command("--max-cost", "0.5", "--seed", "9")

        self.assertEqual(pick.call_args.args[1:], (2, 9, KINDS))

    def test_named_kinds_reach_the_sample(self):
        with patch.object(screen_tool, "pick_sample", return_value=[]) as pick:
            self.run_command("--max-cost", "0.5", "--kinds", "termination, other")

        self.assertEqual(pick.call_args.args[3], ("termination", "other"))

    def test_all_screens_every_row_of_the_tab_and_takes_no_sample(self):
        values = [HEADER] + [[f"https://radar.example.com/{n}", "", f"Case {n}", "Employment", "", "Wage", "", "", ""]
                             for n in (3, 1, 2)]
        with patch.object(screen_tool, "pick_sample") as pick:
            self.assertEqual(self.run_command("--max-cost", "0.5", "--all", values=values, sample=()), 0)

        pick.assert_not_called()
        rows = self.run.call_args.args[4]
        self.assertEqual([(row["Case Name"], row["kind"], row["row_index"]) for row in rows],
                         [("Case 3", None, 2), ("Case 1", None, 3), ("Case 2", None, 4)])

    def test_month_stop_prevents_a_paid_run(self):
        self.assertEqual(self.run_command("--max-cost", "0.5", month_error="budget: stop"), 1)
        self.run.assert_not_called()

    def test_sheet_without_a_needed_column_stops_before_paying(self):
        self.assertEqual(self.run_command("--max-cost", "0.5", values=[["Radar Link"], ["x"]]), 1)
        self.run.assert_not_called()


class TestExportCommand(unittest.TestCase):

    def export(self, old_values, *extra, entries=None, category="employment_wages",
               experts=([{"name": "Ann Lee", "title": "Toxicology", "retainer": False}], None), final=None):
        parsed = args("export", "--link", LINK, "--category", category, *extra)
        if entries is None:
            entries = [{"radar_link": "r", "status": "held", "version": "v1", "error": "parse: x", "flags": [],
                        "kind": "thin", "row": {"Case Name": "Case 1", "row_index": 2}, "result": None}]
        self.write = MagicMock(return_value=(10, None))
        self.clear = MagicMock(return_value=(True, None))
        self.csv = MagicMock(return_value=("path", None))
        self.experts = MagicMock(return_value=experts)
        if final is None:
            final = ([HEADER, ["r", "", "Case 1", "", "", "", "", "", ""]], None)
        read = MagicMock(side_effect=lambda _service, _sheet, name: final if "Final" in name else (old_values, None))
        titles = [{"title": "Final", "sheetId": 5}]
        if old_values is not None:
            titles += [{"title": "Screening results", "sheetId": 6}, {"title": "Specialty shortlist", "sheetId": 7}]
        with patch.multiple(
            screen_tool, get_db_pool=MagicMock(), get_service=MagicMock(return_value="service"),
            get_tabs=MagicMock(return_value=(titles, None)),
            get_sheet_values=read,
            load_screening_prompts=MagicMock(return_value=(PROMPTS, None)),
            load_screenings=MagicMock(return_value=(entries, None)),
            write_table=self.write, clear_range=self.clear, save_csv=self.csv,
        ), patch("enrichment.screening_staff.load_usable_experts", self.experts):
            return screen_tool.export_command(parsed)

    def test_new_tabs_are_written_and_the_input_tab_never_is(self):
        self.assertEqual(self.export(None), 0)

        self.assertEqual([call.args[2] for call in self.write.call_args_list],
                         ["Screening results", "Specialty shortlist"])
        self.assertEqual({call.args[1] for call in self.write.call_args_list}, {"sheet-1"})
        self.assertEqual(self.csv.call_count, 2)
        self.clear.assert_not_called()

    def test_specialties_are_grouped_by_the_category_being_exported(self):
        with patch.object(screen_tool, "load_groups", return_value=([], None)) as groups:
            self.assertEqual(self.export(None, category="consumer_claims"), 0)

        self.assertEqual(groups.call_args.args, (screen_tool.SPECIALTY_GROUPS_PATH, "consumer_claims"))

    def test_tab_with_data_is_left_alone_unless_replace_is_given(self):
        old = [["a"] * 40] * 9

        self.assertEqual(self.export(old), 1)
        self.write.assert_not_called()

        self.assertEqual(self.export(old, "--replace"), 0)
        self.assertEqual(self.write.call_count, 2)
        self.assertTrue(self.clear.called)

    def test_tab_that_is_also_an_input_tab_is_refused(self):
        self.assertEqual(self.export(None, "--case-tab", "Final", "--replace"), 1)
        self.write.assert_not_called()

    def test_results_of_an_older_prompt_are_left_out(self):
        entries = [{"radar_link": "r", "status": "held", "version": "v0", "error": "parse: x", "flags": [],
                    "kind": "thin", "row": {"Case Name": "Old", "row_index": 2}, "result": None}]

        self.assertEqual(self.export(None, entries=entries), 1)
        self.write.assert_not_called()

    def priority_case(self):
        needed = {"specialty": "Medical toxicologist", "relevant_experience": "e", "question_to_evaluate": "q"}
        other = {"specialty": "Archaeologist", "relevant_experience": "e", "question_to_evaluate": "q"}
        result = {"decision": "PRIORITY", "case_name": "Case 1", "radar_link": "r", "primary_expert": needed,
                  "secondary_expert": other, "documented_amount_usd": None, "amount_basis": None,
                  "other_stakes_signal": None}
        return [{"radar_link": "r", "status": "ok", "version": "v1", "error": None, "flags": [], "kind": None,
                 "row": {"Case Name": "Case 1", "row_index": 2}, "result": result}]

    def test_experts_are_added_to_both_tabs_only_when_asked(self):
        self.assertEqual(self.export(None, entries=self.priority_case()), 0)
        self.experts.assert_not_called()
        for call in self.write.call_args_list:
            self.assertNotIn("expert", call.args[3])

        self.assertEqual(self.export(None, "--experts", entries=self.priority_case()), 0)
        cases, shortlist, missing = [call.args for call in self.write.call_args_list]
        self.assertEqual((missing[2], missing[4]), ("No Experts Found", []))
        case = dict(zip(cases[3], cases[4][0], strict=True))
        self.assertEqual((case["expert"], case["second_expert"]), ("Ann Lee", "RECRUIT: ARCHAEOLOGIST"))
        found = {row[0]: dict(zip(shortlist[3], row, strict=True))["expert"] for row in shortlist[4]}
        self.assertEqual(found["Archaeologist"], "RECRUIT: ARCHAEOLOGIST")

    def test_cases_nobody_covers_get_a_tab_of_their_own(self):
        nobody = ([{"name": "Bo Ray", "title": "Appraiser", "retainer": False}], None)

        self.assertEqual(self.export(None, "--experts", entries=self.priority_case(), experts=nobody), 0)

        _service, _sheet, tab, header, rows = self.write.call_args_list[2].args
        self.assertEqual(tab, "No Experts Found")
        self.assertEqual(dict(zip(header, rows[0], strict=True))["case_name"], "Case 1")
        self.assertEqual(self.csv.call_count, 3)

    def test_results_of_other_sheets_in_the_category_are_left_out_of_every_tab(self):
        other = self.priority_case()[0]
        other = {**other, "radar_link": "other", "row": {"Case Name": "Elsewhere", "row_index": 2},
                 "result": {**other["result"], "case_name": "Elsewhere", "radar_link": "other"}}
        nobody = ([{"name": "Bo Ray", "title": "Appraiser", "retainer": False}], None)
        final = ([HEADER, ["x", "", "Not screened"], ["r", "", "Case 1"]], None)

        self.assertEqual(self.export(None, "--experts", entries=[other, *self.priority_case()], experts=nobody,
                                     final=final), 0)

        cases, shortlist, missing = [call.args for call in self.write.call_args_list]
        self.assertEqual([dict(zip(cases[3], item, strict=True))["sheet_row"] for item in cases[4]], [3])
        self.assertNotIn("Elsewhere", str(cases[4]) + str(shortlist[4]) + str(missing[4]))
        self.assertEqual(len(missing[4]), 1)

    def test_nothing_is_written_when_the_input_tab_cannot_be_read_or_holds_no_result(self):
        for final in ((None, "read: 503"), ([], None), ([HEADER, ["x", "", "Not screened"]], None)):
            with self.subTest(final=final):
                self.assertEqual(self.export(None, final=final), 1)
                self.write.assert_not_called()

    def test_the_three_tabs_must_differ(self):
        self.assertEqual(self.export(None, "--experts", "--missing-tab", "Screening results",
                                     entries=self.priority_case()), 1)
        self.write.assert_not_called()

    def test_unreadable_or_empty_expert_list_stops_before_writing(self):
        for experts in ((None, "db: load experts: X"), ([], None)):
            with self.subTest(experts=experts):
                self.assertEqual(self.export(None, "--experts", entries=self.priority_case(), experts=experts), 1)
                self.write.assert_not_called()


class TestMain(unittest.TestCase):

    def test_command_goes_to_its_function(self):
        for command in ("run", "export"):
            with self.subTest(command=command), \
                    patch.object(screen_tool, "parse_args", return_value=SimpleNamespace(command=command)), \
                    patch.object(screen_tool, f"{command}_command", return_value=7) as function:
                self.assertEqual(screen_tool.main(), 7)
                function.assert_called_once()


if __name__ == "__main__":
    unittest.main()
