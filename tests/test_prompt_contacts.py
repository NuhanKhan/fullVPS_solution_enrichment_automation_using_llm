import unittest

from enrichment.extract import validate_extract
from enrichment.pipeline import correct_extract, load_prompts


class TestPromptContacts(unittest.TestCase):
    def setUp(self):
        prompts, error = load_prompts("giulio_zuccoli_neuroradiology")
        self.assertIsNone(error)
        self.rules = prompts["oneliner_rules"]
        self.case = {
            "case_name_short": "A v B",
            "expert_fit": "strong_fit",
            "attorneys": [{"last_name": "A", "email": None, "phone": "123", "address": "First St"}, {"last_name": "B", "email": None}],
            "outreach_one_liner": "I came across A v B involving a disputed scan.",
        }

    def corrected(self, **changes):
        data, error = validate_extract({**self.case, **changes})
        self.assertIsNone(error)
        return correct_extract(data, 2, self.rules)

    def test_ineligible_outreach_is_null_even_if_model_supplies_a_line(self):
        for change in ({"expert_fit": "not_fit"}, {"case_name_short": None}, {"attorneys": [{}]}):
            for line in (None, self.case["outreach_one_liner"]):
                with self.subTest(change=change, line=line):
                    result = self.corrected(**change, outreach_one_liner=line)
                    self.assertIsNone(result["outreach_one_liner"])
                    self.assertIsNone(result["extract_warning"])

    def test_eligible_line_preserved_without_guessing_firm_contacts(self):
        result = self.corrected(expert_fit="possible_fit")
        self.assertEqual(result["outreach_one_liner"], self.case["outreach_one_liner"])
        self.assertEqual(result["attorneys"], self.case["attorneys"])

    def test_missing_eligible_line_warns_without_inventing_outreach(self):
        result = self.corrected(outreach_one_liner=None)
        self.assertIsNone(result["outreach_one_liner"])
        self.assertIn("blank", result["extract_warning"])
