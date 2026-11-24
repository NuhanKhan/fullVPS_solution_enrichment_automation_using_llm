import copy
import unittest

from enrichment.reading_extract import extract_from_reading

SUMMARY = "The plaintiff sues a clinic over a missed diagnosis and a premature discharge."

READING = {
    "case_name_short": "A v B",
    "plaintiff_firm": "Ruiz LLP",
    "claim_amount": "500000",
    "summary": SUMMARY,
    "claims": ["medical malpractice", " wrongful death "],
    "attorneys": [
        {"first_name": "Ana", "last_name": "Ruiz", "email": "ana@example-firm.test",
         "phone": "555-0100", "address": "1 Main St", "firm": "Ruiz Law", "side": "plaintiff"},
        {"first_name": "Bo", "last_name": "Li", "email": None,
         "phone": None, "address": "1 Main St", "firm": "Ruiz Law", "side": "plaintiff"},
        {"first_name": "Dee", "last_name": "Okafor", "email": None,
         "phone": None, "address": None, "firm": "Okafor Law", "side": "defendant"},
    ],
}

EXPECTED_KEYS = {
    "attorneys",
    "case_name_short",
    "claim_amount",
    "nature_of_suit",
    "outreach_one_liner",
    "plaintiff_firm",
    "summary",
}


class TestExtractFromReading(unittest.TestCase):

    def test_the_reading_case_fields_are_copied(self):
        extract = extract_from_reading(READING)

        self.assertEqual(extract["case_name_short"], "A v B")
        self.assertEqual(extract["plaintiff_firm"], "Ruiz LLP")
        self.assertEqual(extract["claim_amount"], "500000")
        self.assertEqual(extract["summary"], SUMMARY)

    def test_the_claims_are_joined_into_nature_of_suit(self):
        extract = extract_from_reading(READING)

        self.assertEqual(extract["nature_of_suit"], "medical malpractice; wrongful death")

    def test_no_claims_gives_an_empty_nature_of_suit(self):
        for claims in ([], None):
            with self.subTest(claims=claims):
                self.assertEqual(extract_from_reading({**READING, "claims": claims})["nature_of_suit"], "")

    def test_entries_that_are_not_text_or_blank_are_left_out(self):
        claims = ["negligence", "", "  ", 5, None, {"a": "b"}, " injury "]

        extract = extract_from_reading({**READING, "claims": claims})

        self.assertEqual(extract["nature_of_suit"], "negligence; injury")

    def test_the_one_liner_is_blank_on_purpose(self):
        extract = extract_from_reading(READING)

        self.assertEqual(extract["outreach_one_liner"], "")
        self.assertNotIn("extract_warning", extract)

    def test_no_expert_fit_or_confidence_is_invented(self):
        extract = extract_from_reading(READING)

        self.assertNotIn("expert_fit", extract)
        self.assertNotIn("confidence_score", extract)
        self.assertEqual(set(extract), EXPECTED_KEYS)

    def test_every_attorney_keeps_its_side(self):
        extract = extract_from_reading(READING)

        self.assertEqual([attorney["side"] for attorney in extract["attorneys"]],
                         ["plaintiff", "plaintiff", "defendant"])

    def test_phone_and_address_are_shared_before_the_complaint_wide_fill(self):
        extract = extract_from_reading(READING)

        bo = extract["attorneys"][1]
        dee = extract["attorneys"][2]
        self.assertEqual((bo["phone"], bo["address"]), ("555-0100", "1 Main St"))
        self.assertEqual((dee["phone"], dee["address"]), ("555-0100", "1 Main St"))

    def test_a_phone_is_shared_inside_a_firm_and_not_taken_from_the_first_firm(self):
        reading = {**READING, "attorneys": [
            {"first_name": "Ana", "last_name": "Ruiz", "phone": "555-0100", "address": "1 Main St"},
            {"first_name": "Dee", "last_name": "Okafor", "phone": "555-0200", "address": "9 Oak Ave"},
            {"first_name": "Eli", "last_name": "Okafor", "phone": None, "address": "9 Oak Ave"},
        ]}

        extract = extract_from_reading(reading)

        self.assertEqual(extract["attorneys"][2]["phone"], "555-0200")

    def test_an_attorney_of_no_firm_takes_the_first_contact_of_the_complaint(self):
        reading = {**READING, "attorneys": [
            {"first_name": "Ana", "last_name": "Ruiz", "phone": "555-0100", "address": "1 Main St"},
            {"first_name": "Dee", "last_name": "Okafor", "phone": "555-0200", "address": "9 Oak Ave"},
            {"first_name": "Eli", "last_name": "Cho", "phone": None, "address": None},
        ]}

        extract = extract_from_reading(reading)

        eli = extract["attorneys"][2]
        self.assertEqual((eli["phone"], eli["address"]), ("555-0100", "1 Main St"))

    def test_the_reading_passed_in_is_not_changed(self):
        original = copy.deepcopy(READING)

        extract_from_reading(READING)

        self.assertEqual(READING, original)

    def test_a_reading_without_attorneys_gives_an_empty_list(self):
        extract = extract_from_reading({**READING, "attorneys": []})

        self.assertEqual(extract["attorneys"], [])

    def test_a_missing_field_is_none(self):
        extract = extract_from_reading({"summary": SUMMARY})

        self.assertIsNone(extract["plaintiff_firm"])
        self.assertIsNone(extract["case_name_short"])
        self.assertIsNone(extract["claim_amount"])
        self.assertEqual(extract["attorneys"], [])
        self.assertEqual(extract["nature_of_suit"], "")


if __name__ == "__main__":
    unittest.main()
