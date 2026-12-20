import json
import unittest

from enrichment.screening import (
    build_messages,
    clean_result,
    result_flags,
    row_error,
    screening_version,
)

ROW = {
    "row_index": 7,
    "Radar Link": "https://radar.example.com/7",
    "Complaint Link": "https://example.com/7.pdf",
    "Case Name": "Doe v. Example Inc.",
    "Case Type": "Employment - Class Action",
    "Summary": "Workers  at 12 sites allege $1.5 million in unpaid\novertime and $25,000 in bonuses.",
    "Claims": "Class Action Claim; Wage and Hour Claims",
    "Nature of Suit": "",
    "Practice Area": "Labor & Employment",
    "Industry": "Retail",
    "Plaintiff Attorney": "Jane Roe",
}

EXPERT = {
    "specialty": "Wage-and-hour damages analyst",
    "relevant_experience": "Payroll reconstruction",
    "question_to_evaluate": "How many overtime hours went unpaid?",
}


def reply(**changes) -> dict:
    data = {
        "case_name": "Doe v. Example Inc.",
        "radar_link": "https://radar.example.com/7",
        "decision": "PRIORITY",
        "primary_expert": dict(EXPERT),
        "secondary_expert": None,
        "disputed_question": "How many hours were worked off the clock?",
        "supporting_case_fact": "Workers at 12 sites allege unpaid overtime.",
        "documented_amount_usd": 1500000,
        "amount_basis": "Alleged unpaid overtime",
        "other_stakes_signal": "12 sites",
        "record_to_check": "Time punches",
        "reason": "A common pay practice at several sites.",
    }
    data.update(changes)
    return data


class TestBuildMessages(unittest.TestCase):

    def test_category_guidance_is_appended_to_the_shared_prompt_word_for_word(self):
        messages = build_messages("SHARED", "GUIDANCE", ROW)

        self.assertEqual(messages[0], {"role": "system", "content": "SHARED\n\nGUIDANCE"})

    def test_the_eight_fields_are_sent_and_nothing_else(self):
        messages = build_messages("SHARED", "GUIDANCE", ROW)

        self.assertEqual(messages[1]["role"], "user")
        self.assertEqual(json.loads(messages[1]["content"]), {
            "Case Name": "Doe v. Example Inc.",
            "Radar Link": "https://radar.example.com/7",
            "Case Type": "Employment - Class Action",
            "Summary": "Workers at 12 sites allege $1.5 million in unpaid overtime and $25,000 in bonuses.",
            "Claims": "Class Action Claim; Wage and Hour Claims",
            "Nature of Suit": "",
            "Practice Area": "Labor & Employment",
            "Industry": "Retail",
        })


class TestVersion(unittest.TestCase):

    def test_a_changed_word_in_either_prompt_or_the_model_gives_a_new_version(self):
        base = screening_version("a", "b", "model-1")

        self.assertEqual(base, screening_version("a", " b\n", "model-1"))
        self.assertNotEqual(base, screening_version("a x", "b", "model-1"))
        self.assertNotEqual(base, screening_version("a", "b x", "model-1"))
        self.assertNotEqual(base, screening_version("a", "b", "model-2"))


class TestRowError(unittest.TestCase):

    def test_missing_columns_are_named(self):
        row = dict(ROW)
        del row["Summary"], row["Claims"]

        self.assertEqual(row_error(row), "read: no column: Summary, Claims")
        self.assertIsNone(row_error(ROW))


class TestCleanResult(unittest.TestCase):

    def test_good_reply_is_kept(self):
        result, error = clean_result(reply(), ROW)

        self.assertIsNone(error)
        self.assertEqual(result, reply())

    def test_case_name_and_link_come_from_the_row_not_the_model(self):
        result, error = clean_result(reply(case_name="Other", radar_link="https://wrong"), ROW)

        self.assertIsNone(error)
        self.assertEqual(result["case_name"], ROW["Case Name"])
        self.assertEqual(result["radar_link"], ROW["Radar Link"])

    def test_decision_must_be_one_of_the_three(self):
        for decision in ("MAYBE", None, "", 3):
            with self.subTest(decision=decision):
                result, error = clean_result(reply(decision=decision), ROW)
                self.assertIsNone(result)
                self.assertEqual(error, "validate: decision is not PRIORITY, REVIEW or SKIP")

    def test_decision_case_and_spaces_do_not_matter(self):
        result, _error = clean_result(reply(decision=" priority "), ROW)

        self.assertEqual(result["decision"], "PRIORITY")

    def test_priority_without_what_the_gates_ask_for_is_malformed(self):
        for field in ("primary_expert", "disputed_question", "supporting_case_fact", "record_to_check"):
            with self.subTest(field=field):
                result, error = clean_result(reply(**{field: None}), ROW)
                self.assertIsNone(result)
                self.assertEqual(error, f"validate: PRIORITY without {field}")

    def test_priority_without_any_stakes_is_malformed(self):
        for basis in (None, "Alleged unpaid overtime"):
            with self.subTest(basis=basis):
                result, error = clean_result(reply(documented_amount_usd=None, amount_basis=basis,
                                                   other_stakes_signal=None), ROW)
                self.assertIsNone(result)
                self.assertEqual(error, "validate: PRIORITY without stakes")

    def test_skip_needs_only_a_reason(self):
        empty = {field: None for field in reply()}
        empty.update(decision="SKIP", reason="Routine back pay.")

        result, error = clean_result(empty, ROW)

        self.assertIsNone(error)
        self.assertEqual(result["decision"], "SKIP")
        self.assertIsNone(result["primary_expert"])

    def test_reason_is_required(self):
        for reason in (None, "  "):
            with self.subTest(reason=reason):
                self.assertEqual(clean_result(reply(reason=reason), ROW)[1], "validate: no reason")

    def test_expert_must_be_an_object_with_the_three_texts(self):
        broken = dict(EXPERT, question_to_evaluate="")
        for field in ("primary_expert", "secondary_expert"):
            for value in ("Economist", [EXPERT], broken, {"specialty": "Economist"}):
                with self.subTest(field=field, value=value):
                    self.assertEqual(clean_result(reply(**{field: value}), ROW)[1],
                                     f"validate: {field} is not a complete expert")

    def test_text_field_that_is_not_text_is_malformed(self):
        self.assertEqual(clean_result(reply(record_to_check=["a"]), ROW)[1],
                         "validate: record_to_check is not text")

    def test_blank_text_becomes_none(self):
        self.assertIsNone(clean_result(reply(amount_basis=" "), ROW)[0]["amount_basis"])

    def test_amount_written_as_text_is_read(self):
        self.assertEqual(clean_result(reply(documented_amount_usd="$1,500,000"), ROW)[0]["documented_amount_usd"],
                         1500000)

    def test_amount_that_is_not_a_number_is_malformed(self):
        for amount in ("about a million", True, float("nan"), -5, [1]):
            with self.subTest(amount=amount):
                self.assertEqual(clean_result(reply(documented_amount_usd=amount), ROW)[1],
                                 "validate: documented_amount_usd is not an amount")

    def test_reply_that_is_not_an_object_or_lacks_the_decision_is_malformed(self):
        self.assertEqual(clean_result(["x"], ROW)[1], "validate: not a JSON object")
        self.assertEqual(clean_result({"type": "json_object"}, ROW)[1],
                         "validate: decision is not PRIORITY, REVIEW or SKIP")


class TestResultFlags(unittest.TestCase):

    def flags(self, row=ROW, **changes):
        result, error = clean_result(reply(**changes), row)
        self.assertIsNone(error)
        return result_flags(result, row)

    def test_supported_result_has_no_flag(self):
        self.assertEqual(self.flags(), [])
        self.assertEqual(self.flags(documented_amount_usd=25000), [])

    def test_amount_that_is_not_in_the_row_is_flagged(self):
        self.assertEqual(self.flags(documented_amount_usd=900000), ["amount not found in the row"])

    def test_amount_without_a_basis_is_flagged(self):
        self.assertEqual(self.flags(amount_basis=None), ["amount without a basis"])

    def test_advanced_row_without_a_summary_is_flagged(self):
        row = dict(ROW, Summary=" ")

        self.assertIn("no summary in the row", self.flags(row=row, documented_amount_usd=None))
        self.assertEqual(self.flags(row=row, decision="SKIP", documented_amount_usd=None), [])

    def test_review_that_names_no_record_is_flagged(self):
        self.assertEqual(self.flags(decision="REVIEW", record_to_check=None), ["review names no record or fact"])


if __name__ == "__main__":
    unittest.main()
