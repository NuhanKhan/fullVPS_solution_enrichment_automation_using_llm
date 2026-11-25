import json
import os
import tempfile
import unittest
from pathlib import Path

from enrichment.claims_filter import claims_lane, claims_of, load_claims_filter
from enrichment.config import CLAIMS_FILTERS_PATH, PROMPTS_DIR

EXPERT = "sameer_somal_defamation_valuations"

EXPECTED_FILE = {
    EXPERT: {
        "text_columns": ["Claims", "Nature of Suit", "Case Type", "Summary", "AI", "Practice Area"],
        "read_words": ["defam", "libel", "slander", "false light", "disparag", "reputation",
                       "falsehood", "invasion of privacy"],
        "read_claims": ["Tortious Interference Claims", "Privacy Claims", "Intellectual Property Claims",
                        "False Designation of Origin", "Trademark Infringement"],
        "skip_claims": ["Lemon Law Claims", "Product Liability Claims"],
    },
}

FILTER_KEYS = ("text_columns", "read_words", "read_claims", "skip_claims")


def write_filter(data) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(data, handle)
    return handle.name


def filter_entry(**changes) -> dict:
    entry = {key: ["one"] for key in FILTER_KEYS}
    entry.update(changes)
    return entry


class TestClaimsFiltersFile(unittest.TestCase):

    def test_the_data_file_has_exactly_the_one_expert_and_its_rules(self):
        with open(CLAIMS_FILTERS_PATH, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), EXPECTED_FILE)

    def test_every_expert_in_the_file_has_a_prompt_file(self):
        with open(CLAIMS_FILTERS_PATH, encoding="utf-8") as handle:
            data = json.load(handle)

        for expert in data:
            with self.subTest(expert=expert):
                path = os.path.join(PROMPTS_DIR, "experts", f"{expert}.txt")
                self.assertTrue(Path(path).is_file(), path)


class TestLoadClaimsFilter(unittest.TestCase):

    def test_the_real_expert_loads(self):
        claims_filter, error = load_claims_filter(EXPERT)

        self.assertIsNone(error)
        self.assertEqual(claims_filter, EXPECTED_FILE[EXPERT])

    def test_an_expert_without_an_entry_is_an_error(self):
        claims_filter, error = load_claims_filter("no_such_expert")

        self.assertIsNone(claims_filter)
        self.assertTrue(error.startswith("claims: "), error)
        self.assertIn("no_such_expert", error)

    def test_an_empty_skip_list_is_allowed(self):
        path = write_filter({EXPERT: filter_entry(skip_claims=[])})

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(error)
        self.assertEqual(claims_filter["skip_claims"], [])

    def test_every_missing_key_is_an_error(self):
        for key in FILTER_KEYS:
            with self.subTest(key=key):
                entry = filter_entry()
                entry.pop(key)
                path = write_filter({EXPERT: entry})

                claims_filter, error = load_claims_filter(EXPERT, path)

                self.assertIsNone(claims_filter)
                self.assertTrue(error.startswith("claims: "), error)
                self.assertIn(key, error)

    def test_an_unknown_key_is_an_error(self):
        path = write_filter({EXPERT: filter_entry(extra_words=["defam"])})

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(claims_filter)
        self.assertIn("extra_words", error)

    def test_a_value_that_is_not_a_list_is_an_error(self):
        for key in FILTER_KEYS:
            with self.subTest(key=key):
                path = write_filter({EXPERT: filter_entry(**{key: "defam"})})

                claims_filter, error = load_claims_filter(EXPERT, path)

                self.assertIsNone(claims_filter)
                self.assertIn(key, error)

    def test_a_list_that_holds_a_non_string_is_an_error(self):
        path = write_filter({EXPERT: filter_entry(read_words=["defam", 3])})

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(claims_filter)
        self.assertIn("read_words", error)

    def test_a_list_that_holds_a_blank_string_is_an_error(self):
        path = write_filter({EXPERT: filter_entry(skip_claims=["Lemon Law Claims", "  "])})

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(claims_filter)
        self.assertIn("skip_claims", error)

    def test_an_empty_text_columns_or_read_words_list_is_an_error(self):
        for key in ("text_columns", "read_words"):
            with self.subTest(key=key):
                path = write_filter({EXPERT: filter_entry(**{key: []})})

                claims_filter, error = load_claims_filter(EXPERT, path)

                self.assertIsNone(claims_filter)
                self.assertIn(key, error)

    def test_an_entry_that_is_not_an_object_is_an_error(self):
        path = write_filter({EXPERT: ["Claims"]})

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(claims_filter)
        self.assertTrue(error.startswith("claims: "), error)

    def test_a_file_that_is_not_an_object_is_an_error(self):
        path = write_filter([EXPERT])

        claims_filter, error = load_claims_filter(EXPERT, path)

        self.assertIsNone(claims_filter)
        self.assertTrue(error.startswith("claims: "), error)

    def test_broken_json_is_an_error(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            handle.write('{"expert": [')
        try:
            claims_filter, error = load_claims_filter(EXPERT, handle.name)
        finally:
            os.unlink(handle.name)

        self.assertIsNone(claims_filter)
        self.assertTrue(error.startswith("claims: "), error)

    def test_a_missing_file_is_an_error(self):
        claims_filter, error = load_claims_filter(EXPERT, "/does/not/exist/claims_filters.json")

        self.assertIsNone(claims_filter)
        self.assertTrue(error.startswith("claims: "), error)


class TestClaimsOf(unittest.TestCase):

    def test_a_cell_is_split_at_semicolons_and_stripped(self):
        self.assertEqual(claims_of({"Claims": "One; Two ; ;Three"}), ["One", "Two", "Three"])

    def test_a_blank_cell_has_no_claims(self):
        self.assertEqual(claims_of({"Claims": ""}), [])

    def test_a_missing_cell_has_no_claims(self):
        self.assertEqual(claims_of({}), [])

    def test_a_cell_of_only_semicolons_has_no_claims(self):
        self.assertEqual(claims_of({"Claims": "; ;"}), [])


class TestClaimsLane(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.claims_filter, error = load_claims_filter(EXPERT)
        if error:
            raise RuntimeError(error)

    def lane(self, row: dict) -> str:
        return claims_lane(row, self.claims_filter)

    def test_no_claims_at_all_is_read(self):
        self.assertEqual(self.lane({}), "read")
        self.assertEqual(self.lane({"Claims": ""}), "read")
        self.assertEqual(self.lane({"Claims": "; ;"}), "read")

    def test_a_read_word_anywhere_in_the_text_columns_is_read(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims", "Summary": "A defamation claim"}), "read")

    def test_upper_and_lower_case_read_the_same(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims", "Summary": "DEFAMATION per se"}), "read")
        self.assertEqual(self.lane({"Claims": "Contract Claims", "Summary": "Defamation per se"}), "read")

    def test_a_read_word_in_the_file_may_have_upper_case_letters(self):
        claims_filter = filter_entry(text_columns=["Summary"], read_words=["Libel"])

        self.assertEqual(claims_lane({"Claims": "Contract Claims", "Summary": "for libel"}, claims_filter), "read")

    def test_a_word_is_never_built_from_two_cells(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims def", "Nature of Suit": "amation"}), "native_only")

    def test_a_read_word_in_a_text_column_other_than_claims_is_read(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims", "Nature of Suit": "Libel"}), "read")

    def test_a_read_word_beats_a_skip_claim(self):
        self.assertEqual(self.lane({"Claims": "Lemon Law Claims", "Summary": "libel"}), "read")

    def test_a_read_claim_is_read(self):
        self.assertEqual(self.lane({"Claims": "Trademark Infringement"}), "read")
        self.assertEqual(self.lane({"Claims": "Contract Claims; Privacy Claims"}), "read")

    def test_a_read_claim_beats_the_same_claim_in_the_skip_list(self):
        claims_filter = {
            "text_columns": ["Claims"],
            "read_words": ["unlikelyword"],
            "read_claims": ["Both Claims"],
            "skip_claims": ["Both Claims"],
        }

        self.assertEqual(claims_lane({"Claims": "Both Claims"}, claims_filter), "read")

    def test_a_skip_claim_is_left_out(self):
        self.assertEqual(self.lane({"Claims": "Lemon Law Claims"}), "leave_out")
        self.assertEqual(self.lane({"Claims": "Contract Claims; Product Liability Claims"}), "leave_out")

    def test_a_claim_that_only_contains_a_skip_claim_is_not_equal_to_it(self):
        self.assertEqual(self.lane({"Claims": "Lemon Law Claims and Consumer Protection"}), "native_only")

    def test_any_other_claim_is_native_text_only(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims"}), "native_only")

    def test_a_missing_text_column_counts_as_blank(self):
        self.assertEqual(self.lane({"Claims": "Contract Claims"}), "native_only")
        self.assertEqual(self.lane({"Claims": "Contract Claims", "AI": "defamation"}), "read")
