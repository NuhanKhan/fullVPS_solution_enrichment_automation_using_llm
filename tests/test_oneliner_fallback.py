import unittest

from enrichment.config import ONELINER_FALLBACKS_PATH
from enrichment.oneliner_fallback import (
    build_fallback_one_liner,
    is_unusable_one_liner,
    load_fallbacks,
    resolve_one_liner,
    rules_for_expert,
)

RULES = {
    "openers": ["I came across", "I stumbled upon"],
    "tail": "and wanted to connect about expert review.",
    "generic_issue": "the issues alleged",
    "generic_suits": ["other", "non_relevant_case"],
}

BERKOWITZ_RULES = {
    "openers": ["I came across", "I stumbled upon"],
    "angle_template": "and was wondering if expert witness support in {angle} would be valuable to your team?",
    "angle_by_suit": {"motor_vehicle_collision": "trucking and transportation safety"},
    "default_angle": "transportation safety",
}

FALLBACKS = {"default": RULES, "transport_expert": BERKOWITZ_RULES}


def extract(**overrides):
    data = {
        "case_name_short": "Smith v Jones",
        "expert_fit": "strong_fit",
        "nature_of_suit": None,
        "primary_technical_issue": None,
        "primary_issue": None,
        "primary_failure_type": None,
        "primary_causation_issue": None,
        "outreach_one_liner": None,
    }
    data.update(overrides)
    return data


def line_with_issue(issue):
    return f"I came across Smith v Jones involving {issue} and wanted to connect about expert review."


class TestResolveOneLiner(unittest.TestCase):

    def test_real_one_liner_is_kept(self):
        one_liner = "I came across Smith v Jones involving a fall."
        result, used_fallback = resolve_one_liner(extract(outreach_one_liner=one_liner), 2, RULES)
        self.assertEqual(result, one_liner)
        self.assertFalse(used_fallback)

    def test_blank_and_null_like_one_liners_are_replaced(self):
        expected = line_with_issue("the issues alleged")
        for blank in (None, "", "   ", "null", "NULL", " n/a ", "na", "None", "undefined", "nan"):
            with self.subTest(value=blank):
                result, used_fallback = resolve_one_liner(extract(outreach_one_liner=blank), 2, RULES)
                self.assertEqual(result, expected)
                self.assertTrue(used_fallback)

    def test_placeholder_or_template_leftovers_are_replaced(self):
        unusable = (
            "I came across [CASE_NAME] involving a fall.",
            "GENERATE_ONE_LINER_FROM_THE_CASE",
            "extract_real_case_summary_here",
            "WRITE_A_ONE_LINER_FOR_THIS_CASE",
            "...and the case involves a fall",
            "Too short line",
        )
        expected = line_with_issue("the issues alleged")
        for value in unusable:
            with self.subTest(value=value):
                self.assertTrue(is_unusable_one_liner(value))
                result, used_fallback = resolve_one_liner(extract(outreach_one_liner=value), 2, RULES)
                self.assertEqual(result, expected)
                self.assertTrue(used_fallback)

    def test_a_real_one_liner_is_usable(self):
        self.assertFalse(is_unusable_one_liner("I came across Smith v Jones involving a fall."))


class TestBuildFallbackOneLiner(unittest.TestCase):

    def test_not_fit_fallback_has_no_tail(self):
        case = extract(expert_fit="not_fit", primary_technical_issue="a faulty brake caliper")
        self.assertEqual(
            build_fallback_one_liner(case, 4, RULES),
            "I came across Smith v Jones involving a faulty brake caliper.",
        )

    def test_fit_fallback_ends_with_the_expert_tail(self):
        case = extract(expert_fit="possible_fit", primary_technical_issue="a faulty brake caliper")
        self.assertEqual(
            build_fallback_one_liner(case, 4, RULES),
            "I came across Smith v Jones involving a faulty brake caliper "
            "and wanted to connect about expert review.",
        )

    def test_opener_alternates_by_row_index(self):
        case = extract(primary_technical_issue="a faulty brake caliper")
        self.assertTrue(build_fallback_one_liner(case, 2, RULES).startswith("I came across "))
        self.assertTrue(build_fallback_one_liner(case, 3, RULES).startswith("I stumbled upon "))
        self.assertEqual(build_fallback_one_liner(case, 4, RULES), build_fallback_one_liner(case, 2, RULES))

    def test_issue_prefers_primary_issue_fields_then_suit_then_generic(self):
        cases = (
            (extract(primary_technical_issue="defective_latch", primary_issue="door collapse"), "defective latch"),
            (extract(primary_issue="door_collapse"), "door collapse"),
            (extract(primary_failure_type="weld_failure"), "weld failure"),
            (extract(primary_causation_issue="poor_inspection"), "poor inspection"),
            (extract(nature_of_suit="premises_liability"), "premises liability"),
            (extract(nature_of_suit="other"), "the issues alleged"),
        )
        for case, issue in cases:
            with self.subTest(issue=issue):
                self.assertEqual(
                    build_fallback_one_liner({**case, "expert_fit": "not_fit"}, 2, RULES),
                    f"I came across Smith v Jones involving {issue}.",
                )

    def test_generic_suit_is_not_used_as_the_issue(self):
        for suit in ("non_relevant_case", "Non_Relevant_Case", "OTHER"):
            with self.subTest(suit=suit):
                self.assertEqual(
                    build_fallback_one_liner({**extract(nature_of_suit=suit), "expert_fit": "not_fit"}, 2, RULES),
                    "I came across Smith v Jones involving the issues alleged.",
                )

    def test_blank_case_name_becomes_this_matter(self):
        case = {**extract(case_name_short="  ", nature_of_suit="other"), "expert_fit": "not_fit"}
        self.assertEqual(
            build_fallback_one_liner(case, 2, RULES),
            "I came across this matter involving the issues alleged.",
        )

    def test_berkowitz_style_angle_comes_from_the_suit_map(self):
        case = extract(nature_of_suit="motor_vehicle_collision")
        self.assertEqual(
            build_fallback_one_liner(case, 4, BERKOWITZ_RULES),
            "I came across Smith v Jones and was wondering if expert witness support in "
            "trucking and transportation safety would be valuable to your team?",
        )

    def test_berkowitz_style_uses_the_default_angle_for_an_unknown_suit(self):
        case = extract(nature_of_suit="premises_liability")
        self.assertEqual(
            build_fallback_one_liner(case, 4, BERKOWITZ_RULES),
            "I came across Smith v Jones and was wondering if expert witness support in "
            "transportation safety would be valuable to your team?",
        )


class TestRulesForExpert(unittest.TestCase):

    def test_unknown_expert_uses_the_default_rules(self):
        self.assertEqual(rules_for_expert(FALLBACKS, "no_such_expert"), RULES)

    def test_known_expert_uses_its_own_rules(self):
        self.assertEqual(rules_for_expert(FALLBACKS, "transport_expert"), BERKOWITZ_RULES)


class TestFallbacksFile(unittest.TestCase):

    def test_the_project_fallbacks_file_has_a_usable_default(self):
        fallbacks, error = load_fallbacks(ONELINER_FALLBACKS_PATH)
        self.assertIsNone(error)
        rules = rules_for_expert(fallbacks, "no_such_expert")
        self.assertTrue(rules["openers"])
        self.assertTrue(rules["tail"])
        self.assertTrue(rules["generic_issue"])
