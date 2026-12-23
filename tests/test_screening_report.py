import json
import os
import tempfile
import unittest

from enrichment.config import SCREENING_CATEGORIES, SPECIALTY_GROUPS_PATH
from enrichment.screening_report import (
    CASE_COLUMNS,
    MAX_NAMES,
    SHORTLIST_COLUMNS,
    case_rows,
    decision_counts,
    load_groups,
    plain,
    shortlist_rows,
    specialty_group,
)

GROUPS = [
    {"group": "Wage-and-hour damages analyst", "words": ["payroll", "wage and hour"]},
    {"group": "Labor economist", "words": ["economist"]},
]


def expert(specialty: str, question: str) -> dict:
    return {"specialty": specialty, "relevant_experience": "experience", "question_to_evaluate": question}


def entry(number: int, decision: str = "PRIORITY", primary: dict | None = None,
          secondary: dict | None = None, amount: float | None = None, signal: str | None = None) -> dict:
    return {
        "radar_link": f"https://radar.example.com/{number}",
        "status": "ok",
        "error": None,
        "flags": [],
        "kind": "group_wide",
        "row": {"row_index": number, "Complaint Link": f"https://example.com/{number}.pdf",
                "Case Name": f"Case {number}", "Case Type": "Employment", "Claims": "Wage", "Summary": "Text"},
        "result": {
            "case_name": f"Case {number}", "radar_link": f"https://radar.example.com/{number}",
            "decision": decision, "primary_expert": primary, "secondary_expert": secondary,
            "disputed_question": "question", "supporting_case_fact": "fact",
            "documented_amount_usd": amount, "amount_basis": "alleged" if amount else None,
            "other_stakes_signal": signal, "record_to_check": "record", "reason": "reason",
        },
    }


def held(number: int) -> dict:
    item = entry(number)
    item.update(status="held", result=None, error="validate: no reason")
    return item


class TestSpecialtyGroup(unittest.TestCase):

    def test_names_for_one_specialty_come_together(self):
        for name in ("Payroll Analyst", "Wage-and-Hour damages analyst", "wage and  hour expert"):
            with self.subTest(name=name):
                self.assertEqual(specialty_group(name, GROUPS), "Wage-and-hour damages analyst")

    def test_unknown_specialty_keeps_its_own_name(self):
        self.assertEqual(specialty_group("  Industrial   hygienist ", GROUPS), "Industrial hygienist")

    def test_first_matching_group_wins(self):
        self.assertEqual(specialty_group("Payroll economist", GROUPS), "Wage-and-hour damages analyst")

    def test_shipped_groups_load_and_split_the_specialties_the_prompt_names(self):
        groups, error = load_groups(SPECIALTY_GROUPS_PATH, "employment_wages")

        self.assertIsNone(error)
        names = ("payroll analyst", "labor economist", "vocational expert", "labor statistician",
                 "forensic accountant", "business valuation expert")
        self.assertEqual(len({specialty_group(name, groups) for name in names}), len(names))
        with open(SPECIALTY_GROUPS_PATH, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["employment_wages"], groups)

    def test_groups_of_one_category_never_rename_another_categorys_specialties(self):
        groups, error = load_groups(SPECIALTY_GROUPS_PATH, "ip_digital_evidence")

        self.assertIsNone(error)
        self.assertEqual(specialty_group("IP damages economist", groups), "IP damages economist")

    def test_every_category_has_groups_whose_words_can_match(self):
        with open(SPECIALTY_GROUPS_PATH, encoding="utf-8") as f:
            shipped = json.load(f)

        for category in SCREENING_CATEGORIES.values():
            self.assertTrue(shipped.get(category), category)
            for group in shipped[category]:
                self.assertTrue(group["group"].strip(), category)
                self.assertTrue(group["words"], group["group"])
                for word in group["words"]:
                    self.assertEqual(word, plain(word), f"{category}: {word!r}")

    def test_shipped_groups_merge_spellings_and_keep_lookalikes_apart(self):
        cases = {
            "insurance_property_loss": [
                ("Fire origin and cause investigator", "fire cause and origin investigator (CFI)", True),
                ("Firearms examiner", "fire origin and cause investigator", False),
                ("Accident reconstruction engineer", "Dental expert", False),
            ],
            "financial_regulatory": [
                ("Securities economist / financial economist", "securities economist (event study)", True),
                ("Forensic accountant", "forensic accounting (fund tracing)", True),
                ("Antitrust economist", "Securities economist", False),
            ],
            "ip_digital_evidence": [
                ("Patent damages economist or forensic accountant", "IP damages economist", True),
                ("Digital forensics / computer forensics examiner", "forensic computer examiner", True),
                ("Consumer survey expert", "Licensed land surveyor", False),
            ],
            "commercial_professional_liability": [
                ("Forensic accountant / damages economist", "forensic accounting", True),
                ("Legal malpractice / attorney standard of care", "Patent prosecution attorney", False),
            ],
        }
        for category, pairs in cases.items():
            groups, error = load_groups(SPECIALTY_GROUPS_PATH, category)
            self.assertIsNone(error)
            for first, second, same in pairs:
                self.assertEqual(specialty_group(first, groups) == specialty_group(second, groups), same,
                                 f"{category}: {first} / {second}")

    def test_category_without_groups_has_none(self):
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "groups.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"employment_wages": [{"group": "Payroll", "words": ["payroll"]}]}, f)

        self.assertEqual(load_groups(path, "consumer_claims"), ([], None))
        self.assertEqual(load_groups(path, "employment_wages"), ([{"group": "Payroll", "words": ["payroll"]}], None))

    def test_missing_groups_file_is_an_error(self):
        groups, error = load_groups("prompts/screening/none.json", "employment_wages")

        self.assertIsNone(groups)
        self.assertTrue(error.startswith("read: "))


class TestCaseRows(unittest.TestCase):

    def test_every_column_is_filled_from_the_right_place(self):
        item = entry(4, primary=expert("Economist", "Q1"), secondary=expert("Vocational", "Q2"),
                     amount=5000, signal="two sites")
        item["flags"] = ["flag a", "flag b"]

        row = case_rows([item])[0]

        self.assertEqual(list(row), CASE_COLUMNS)
        self.assertEqual(row["decision"], "PRIORITY")
        self.assertEqual(row["sheet_row"], 4)
        self.assertEqual(row["sample_kind"], "group_wide")
        self.assertEqual(row["primary_specialty"], "Economist")
        self.assertEqual(row["primary_question"], "Q1")
        self.assertEqual(row["secondary_specialty"], "Vocational")
        self.assertEqual(row["secondary_question"], "Q2")
        self.assertEqual(row["documented_amount_usd"], 5000)
        self.assertEqual(row["other_stakes_signal"], "two sites")
        self.assertEqual(row["complaint_link"], "https://example.com/4.pdf")
        self.assertEqual(row["flags"], "flag a; flag b")
        self.assertEqual(row["summary"], "Text")

    def test_order_is_priority_review_held_skip(self):
        items = [entry(1, "SKIP"), held(2), entry(3, "REVIEW"), entry(4)]

        rows = case_rows(items)

        self.assertEqual([row["decision"] for row in rows],
                         ["PRIORITY", "REVIEW", "HELD FOR REVIEW", "SKIP"])
        self.assertEqual(rows[2]["reason"], "validate: no reason")
        self.assertEqual(rows[2]["case_name"], "Case 2")

    def test_empty_values_are_empty_cells(self):
        row = case_rows([entry(1, "SKIP")])[0]

        self.assertEqual(row["primary_specialty"], "")
        self.assertEqual(row["documented_amount_usd"], "")

    def test_counts_hold_every_decision(self):
        self.assertEqual(decision_counts([entry(1), held(2), entry(3)]),
                         {"PRIORITY": 2, "REVIEW": 0, "HELD FOR REVIEW": 1, "SKIP": 0})


class TestShortlist(unittest.TestCase):

    def test_only_priority_cases_count_and_each_case_once(self):
        both = entry(1, primary=expert("Payroll analyst", "Q1"), secondary=expert("Wage and hour expert", "Q2"))
        items = [both, entry(2, primary=expert("Payroll analyst", "Q3")),
                 entry(3, "REVIEW", primary=expert("Payroll analyst", "Q4")),
                 entry(4, "SKIP"), held(5)]

        rows = shortlist_rows(items, GROUPS)

        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]), SHORTLIST_COLUMNS)
        self.assertEqual(rows[0]["specialty"], "Wage-and-hour damages analyst")
        self.assertEqual(rows[0]["priority_cases"], 2)
        self.assertEqual(rows[0]["as_primary"], 2)
        self.assertEqual(rows[0]["as_secondary"], 1)
        self.assertEqual(rows[0]["pattern"], "recurring")
        self.assertNotIn("Q4", rows[0]["questions"])

    def test_second_specialty_gets_its_own_line_and_one_case_is_a_one_off(self):
        items = [entry(1, primary=expert("Payroll analyst", "Q1"), secondary=expert("Economist", "Q2")),
                 entry(2, primary=expert("Payroll analyst", "Q3"))]

        rows = shortlist_rows(items, GROUPS)

        self.assertEqual([(row["specialty"], row["priority_cases"], row["pattern"]) for row in rows],
                         [("Wage-and-hour damages analyst", 2, "recurring"), ("Labor economist", 1, "one-off")])
        self.assertEqual(rows[1]["questions"], "Q2")

    def test_strongest_amounts_come_first_in_stakes_and_example_links(self):
        items = [entry(number, primary=expert("Economist", f"Q{number}"), amount=amount, signal=signal)
                 for number, amount, signal in ((1, None, "40 workers"), (2, 200000, None),
                                                (3, 900000, "5 sites"), (4, None, None))]

        row = shortlist_rows(items, GROUPS)[0]

        self.assertEqual(row["example_cases"].split("\n"),
                         ["Case 3: https://radar.example.com/3", "Case 2: https://radar.example.com/2",
                          "Case 1: https://radar.example.com/1"])
        self.assertEqual(row["strongest_stakes"].split("\n"),
                         ["$900,000 (alleged); 5 sites", "$200,000 (alleged)", "40 workers"])

    def test_names_the_model_used_are_shown(self):
        items = [entry(1, primary=expert("Payroll analyst", "Q1")),
                 entry(2, primary=expert("payroll  Analyst", "Q1")),
                 entry(3, primary=expert("Wage and hour expert", "Q1"))]

        row = shortlist_rows(items, GROUPS)[0]

        self.assertEqual(row["names_used"], "Payroll analyst; Wage and hour expert")
        self.assertEqual(row["questions"], "Q1")

    def test_names_used_shows_the_most_used_names_and_counts_the_rest(self):
        items = [entry(number, primary=expert(f"Payroll analyst {number}", "Q")) for number in range(1, 13)]
        items += [entry(20, primary=expert("Payroll analyst 12", "Q")), entry(21, primary=expert("payroll analyst 12", "Q"))]

        row = shortlist_rows(items, GROUPS)[0]

        names = row["names_used"].split("; ")
        self.assertEqual(names[0], "Payroll analyst 12")
        self.assertEqual(names[1:3], ["Payroll analyst 1", "Payroll analyst 2"])
        self.assertEqual(len(names), MAX_NAMES + 1)
        self.assertEqual(names[-1], f"and {12 - MAX_NAMES} more")


if __name__ == "__main__":
    unittest.main()
