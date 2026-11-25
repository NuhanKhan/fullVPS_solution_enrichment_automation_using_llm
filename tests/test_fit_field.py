import glob
import os
import unittest

from enrichment.config import EMAIL_LOOKUP_RULES_PATH, PROMPTS_DIR
from enrichment.fit_field import fit_is_missing, required_fit_field
from enrichment.lookup_rules import load_lookup_rules, rule_for_expert
from enrichment.pipeline import load_prompts

DEFAULT_RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}
MORHAIM_RULE = {"field": "morhaim_status", "values": ["qualified", "requires_manual_review"]}
OWN_FIELD_RULE = {"field": "case_fit", "values": ["yes"]}
ALL_NAMED = {"all_named": True}

# The prompts that ask for no fit label at all. Every other prompt reports one in expert_fit,
# except Morhaim, whose own field is named by its lookup rule.
NO_FIT_FIELD_PROMPTS = {
    "anthony_andre_slip_and_fall",
    "kenneth_solomon_slip_and_fall",
    "carl_berkowitz_transportation_safety",
    "cassandre_voltaire_wound_care",
    "kit_darby_aviation",
    "medilex_medical",
    "steve_white_forensic_pathology",
}

OWN_FIT_FIELDS = {
    "jim_wheeler_obgyn": "case_fit",
    "richard_brue_hospitalist": "hospitalist_status",
    "sam_morhaim_periodontics": "morhaim_status",
}


def template_with(keys: list[str], prose: str = "") -> str:
    body = ", ".join(f'"{key}": null' for key in keys)
    return f"Rules first.\n{prose}\nReturn EXACTLY this JSON structure:\n{{\"attorneys\": [], {body}}}"


class TestRequiredFitField(unittest.TestCase):

    def test_expert_fit_key_is_required(self):
        template = template_with(["expert_fit", "case_fit"])

        self.assertEqual(required_fit_field(template, OWN_FIELD_RULE), "expert_fit")

    def test_rule_field_is_used_when_there_is_no_expert_fit(self):
        template = template_with(["morhaim_status", "confidence"])

        self.assertEqual(required_fit_field(template, MORHAIM_RULE), "morhaim_status")

    def test_prompt_without_a_fit_field_requires_nothing(self):
        template = template_with(["summary", "claim_amount"])

        self.assertIsNone(required_fit_field(template, DEFAULT_RULE))
        self.assertIsNone(required_fit_field(template, ALL_NAMED))

    def test_word_in_the_text_is_not_a_key(self):
        template = template_with(["case_fit"], prose="Set expert_fit to strong_fit or possible_fit.")

        self.assertIsNone(required_fit_field(template, DEFAULT_RULE))

    def test_rules_field_that_the_prompt_does_not_ask_for_is_ignored(self):
        template = template_with(["summary"])

        self.assertIsNone(required_fit_field(template, MORHAIM_RULE))

    def test_template_without_a_return_heading_requires_nothing(self):
        self.assertIsNone(required_fit_field('Rules about {"expert_fit": null} only.', DEFAULT_RULE))

    def test_every_real_prompt_gives_the_expected_field(self):
        rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
        self.assertIsNone(error)
        paths = sorted(glob.glob(os.path.join(PROMPTS_DIR, "experts", "*.txt")))
        self.assertTrue(paths)

        for path in paths:
            expert = os.path.splitext(os.path.basename(path))[0]
            with self.subTest(prompt=expert):
                with open(path, encoding="utf-8") as f:
                    template = f.read()
                if expert in NO_FIT_FIELD_PROMPTS:
                    expected = None
                else:
                    expected = OWN_FIT_FIELDS.get(expert, "expert_fit")
                self.assertEqual(required_fit_field(template, rule_for_expert(rules, expert)), expected)


class TestLoadPromptsFitField(unittest.TestCase):

    def test_load_prompts_carries_the_field_of_the_prompt(self):
        expected = {
            "ariel_cohen_emergency_medicine": "expert_fit",
            "sam_morhaim_periodontics": "morhaim_status",
            "kit_darby_aviation": None,
        }
        for expert, field in expected.items():
            with self.subTest(expert=expert):
                prompts, error = load_prompts(expert)

                self.assertIsNone(error)
                self.assertEqual(prompts["fit_field"], field)


class TestFitIsMissing(unittest.TestCase):

    def test_missing_spellings(self):
        for value in (None, "", "   ", "null", " None ", "N/A", "na", "undefined", "NaN", "unknown"):
            with self.subTest(value=value):
                self.assertTrue(fit_is_missing({"expert_fit": value}, "expert_fit"))

    def test_a_missing_key_is_missing(self):
        self.assertTrue(fit_is_missing({}, "expert_fit"))
        self.assertTrue(fit_is_missing({"case_fit": "yes"}, "expert_fit"))

    def test_real_values_are_not_missing(self):
        for value in ("not_fit", "high", "qualified", "not_applicable"):
            with self.subTest(value=value):
                self.assertFalse(fit_is_missing({"expert_fit": value}, "expert_fit"))

    def test_an_expert_without_a_fit_field_is_never_missing(self):
        self.assertFalse(fit_is_missing({}, None))
        self.assertFalse(fit_is_missing({"expert_fit": None}, None))
