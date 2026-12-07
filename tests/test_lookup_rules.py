import json
import os
import tempfile
import unittest
from unittest.mock import patch

from enrichment.config import EMAIL_LOOKUP_RULES_PATH, PROMPTS_DIR
from enrichment.lookup_rules import (
    case_wants_lookup,
    load_lookup_rules,
    rule_for_expert,
)
from enrichment.pipeline import load_prompts

RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}


def write_rules(directory: str, data: dict) -> str:
    path = os.path.join(directory, "email_lookup_rules.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


class TestRealRulesFile(unittest.TestCase):

    def setUp(self):
        self.rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
        self.assertIsNone(error)

    def test_default_rule_is_strong_and_possible_fit(self):
        rule = rule_for_expert(self.rules, "an_expert_with_no_rule")
        self.assertTrue(case_wants_lookup(rule, {"expert_fit": "strong_fit"}))
        self.assertTrue(case_wants_lookup(rule, {"expert_fit": "possible_fit"}))
        self.assertFalse(case_wants_lookup(rule, {"expert_fit": "not_fit"}))

    def test_sedlik_high_and_medium_get_lookups_low_does_not(self):
        rule = rule_for_expert(self.rules, "amanda_sedlik_ehr_nurse_consultant")
        self.assertTrue(case_wants_lookup(rule, {"expert_fit": "high"}))
        self.assertTrue(case_wants_lookup(rule, {"expert_fit": "medium"}))
        self.assertFalse(case_wants_lookup(rule, {"expert_fit": "low"}))

    def test_morhaim_status_field_is_used(self):
        rule = rule_for_expert(self.rules, "sam_morhaim_periodontics")
        self.assertTrue(case_wants_lookup(rule, {"morhaim_status": "qualified"}))
        self.assertTrue(case_wants_lookup(rule, {"morhaim_status": "requires_manual_review"}))
        self.assertFalse(case_wants_lookup(rule, {"morhaim_status": "not_qualified"}))

    def test_berkowitz_and_steve_white_get_lookups_on_fit_cases_only(self):
        for expert in ("carl_berkowitz_transportation_safety", "steve_white_forensic_pathology"):
            with self.subTest(expert=expert):
                rule = rule_for_expert(self.rules, expert)
                self.assertTrue(case_wants_lookup(rule, {"expert_fit": "strong_fit"}))
                self.assertTrue(case_wants_lookup(rule, {"expert_fit": "possible_fit"}))
                self.assertFalse(case_wants_lookup(rule, {"expert_fit": "not_fit"}))
                self.assertFalse(case_wants_lookup(rule, {}))

    def test_voltaire_qualified_and_manual_review_get_lookups(self):
        rule = rule_for_expert(self.rules, "cassandre_voltaire_wound_care")
        self.assertTrue(case_wants_lookup(rule, {"case_fit": "qualified"}))
        self.assertTrue(case_wants_lookup(rule, {"case_fit": "requires_manual_review"}))
        self.assertFalse(case_wants_lookup(rule, {"case_fit": "not_qualified"}))
        self.assertFalse(case_wants_lookup(rule, {}))

    def test_all_named_expert_gets_lookups_without_any_fit(self):
        rule = rule_for_expert(self.rules, "kit_darby_aviation")
        self.assertTrue(case_wants_lookup(rule, {}))
        self.assertTrue(case_wants_lookup(rule, {"expert_fit": "not_fit"}))

    def test_every_expert_in_the_rules_file_has_a_prompt(self):
        for expert in self.rules:
            if expert == "default":
                continue
            path = os.path.join(PROMPTS_DIR, "experts", f"{expert}.txt")
            self.assertTrue(os.path.exists(path), f"no prompt for {expert}")

    def test_every_rule_value_appears_in_that_experts_prompt(self):
        for expert, rule in self.rules.items():
            if expert == "default" or "values" not in rule:
                continue
            path = os.path.join(PROMPTS_DIR, "experts", f"{expert}.txt")
            with open(path, encoding="utf-8") as f:
                prompt = f.read()
            for value in rule["values"]:
                self.assertIn(value, prompt, f"{value} not in the prompt of {expert}")

    def test_every_expert_prompt_has_a_rule_or_uses_the_default_fit_words(self):
        experts_dir = os.path.join(PROMPTS_DIR, "experts")
        for name in sorted(os.listdir(experts_dir)):
            expert = name.removesuffix(".txt")
            with open(os.path.join(experts_dir, name), encoding="utf-8") as f:
                prompt = f.read()
            self.assertTrue(expert in self.rules or "strong_fit" in prompt,
                            f"{expert}: its missing emails would never be looked up")

    def test_andre_has_no_label_so_every_named_attorney_is_looked_up(self):
        self.assertTrue(case_wants_lookup(rule_for_expert(self.rules, "anthony_andre_slip_and_fall"), {}))

    def test_experts_with_their_own_labels_look_up_all_but_the_rejected_cases(self):
        wanted = {
            "jim_wheeler_obgyn": ("case_fit", ["qualified", "requires_manual_review"], "not_qualified"),
            "richard_brue_hospitalist": ("hospitalist_status", ["qualified", "requires_manual_review"],
                                         "not_qualified"),
            "prison_medicine": ("expert_fit", ["fit", "unclear"], "not_fit"),
        }
        for expert, (field, values, rejected) in wanted.items():
            rule = rule_for_expert(self.rules, expert)
            with self.subTest(expert=expert):
                for value in values:
                    self.assertTrue(case_wants_lookup(rule, {field: value}), value)
                self.assertFalse(case_wants_lookup(rule, {field: rejected}))
                self.assertFalse(case_wants_lookup(rule, {}))


class TestCaseWantsLookup(unittest.TestCase):

    def test_missing_or_null_field_means_no_lookup(self):
        self.assertFalse(case_wants_lookup(RULE, {}))
        self.assertFalse(case_wants_lookup(RULE, {"expert_fit": None}))

    def test_values_are_compared_trimmed_and_lower_case(self):
        self.assertTrue(case_wants_lookup(RULE, {"expert_fit": "  Strong_Fit "}))
        self.assertFalse(case_wants_lookup(RULE, {"expert_fit": "STRONG FIT"}))


class TestLoadLookupRules(unittest.TestCase):

    def test_bad_entry_is_an_error_naming_it(self):
        cases = {
            "no_field": {"values": ["strong_fit"]},
            "empty_values": {"field": "expert_fit", "values": []},
            "unknown_key": {"field": "expert_fit", "values": ["strong_fit"], "extra": True},
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, rule in cases.items():
                with self.subTest(name=name):
                    path = write_rules(tmp, {"default": {"all_named": True}, name: rule})
                    rules, error = load_lookup_rules(path)
                    self.assertIsNone(rules)
                    self.assertIn(name, error)

    def test_missing_default_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_rules(tmp, {"an_expert": {"all_named": True}})
            rules, error = load_lookup_rules(path)
        self.assertIsNone(rules)
        self.assertIn("default", error)


class TestLoadPromptsWarning(unittest.TestCase):

    def test_warning_when_the_prompt_has_no_strong_fit_and_no_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_rules(tmp, {"default": RULE})
            with patch("enrichment.pipeline.EMAIL_LOOKUP_RULES_PATH", path), \
                    self.assertLogs(level="WARNING") as captured:
                prompts, error = load_prompts("prison_medicine")

        self.assertIsNone(error)
        self.assertEqual(prompts["lookup_rule"], {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]})
        output = "\n".join(captured.output)
        self.assertIn("no email lookups will run", output)
        self.assertIn("prison_medicine", output)
        self.assertIn(path, output)
