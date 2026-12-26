import unittest

from enrichment.screening_sample import (
    KINDS,
    all_rows,
    kind_counts,
    pick_sample,
    results_of_tab,
    row_kind,
)


def row(number: int = 1, **values) -> dict:
    data = {
        "row_index": number + 1,
        "Radar Link": f"https://radar.example.com/{number}",
        "Case Type": "Employment",
        "Claims": "Employment Claims",
        "Summary": f"A former clerk, number {number}, sued over an unrelated matter at the workplace last year.",
    }
    data.update(values)
    return data


class TestRowKind(unittest.TestCase):

    def test_no_summary_is_thin_whatever_the_labels_say(self):
        self.assertEqual(row_kind(row(Summary=" ", Claims="Class Action Claim")), "thin")

    def test_class_paga_and_collective_cases_are_group_wide(self):
        self.assertEqual(row_kind(row(Claims="Class Action Claim; Wage and Hour Claims")), "group_wide")
        self.assertEqual(row_kind(row(Claims="Private Attorneys General Act (PAGA)")), "group_wide")
        self.assertEqual(row_kind(row(Summary="A collective action over unpaid overtime for drivers.")), "group_wide")

    def test_commission_bonus_and_equity_are_complex_compensation(self):
        for words in ("unpaid commissions", "a withheld bonus", "stock options", "deferred compensation"):
            with self.subTest(words=words):
                self.assertEqual(row_kind(row(Claims="Wage and Hour Claims",
                                              Summary=f"A former manager alleges {words} were not paid.")),
                                 "complex_compensation")

    def test_wage_claim_of_one_person_is_individual_wage(self):
        self.assertEqual(row_kind(row(Claims="Wage and Hour Claims; Employment Claims",
                                      Summary="A cook was fired and not paid overtime.")), "individual_wage")

    def test_firing_without_a_wage_claim_is_termination(self):
        self.assertEqual(row_kind(row(Summary="The company terminated her after she complained.")), "termination")
        self.assertEqual(row_kind(row(**{"Case Type": "Employment - Wrongful Termination"})), "termination")

    def test_everything_else_is_other(self):
        self.assertEqual(row_kind(row()), "other")


class TestPickSample(unittest.TestCase):

    def rows(self) -> list[dict]:
        rows = []
        for number in range(40):
            changes = [
                {"Summary": ""},
                {"Claims": "Class Action Claim"},
                {"Summary": f"Manager {number} alleges unpaid commissions."},
                {"Claims": "Wage and Hour Claims"},
            ][number % 4]
            rows.append(row(number, **changes))
        return rows

    def test_each_kind_gives_the_same_number_of_rows(self):
        picked = pick_sample(self.rows(), per_kind=3, seed=1)

        self.assertEqual(kind_counts(picked), {"thin": 3, "group_wide": 3, "complex_compensation": 3,
                                               "individual_wage": 3, "termination": 0, "other": 0})
        self.assertEqual(list(kind_counts(picked)), list(KINDS))

    def test_only_the_named_kinds_are_picked(self):
        picked = pick_sample(self.rows(), per_kind=3, seed=1, kinds=("thin", "individual_wage"))

        self.assertEqual({kind: count for kind, count in kind_counts(picked).items() if count},
                         {"thin": 3, "individual_wage": 3})

    def test_a_larger_sample_of_fewer_kinds_keeps_the_rows_of_the_smaller_one(self):
        small = pick_sample(self.rows(), 3, 1)
        large = pick_sample(self.rows(), 8, 1, kinds=("group_wide",))

        self.assertEqual([item["Radar Link"] for item in small if item["kind"] == "group_wide"],
                         [item["Radar Link"] for item in large[:3]])

    def test_order_of_the_sheet_does_not_change_the_sample_and_the_seed_does(self):
        rows = self.rows()
        first = [item["Radar Link"] for item in pick_sample(rows, 3, 1)]

        self.assertEqual(first, [item["Radar Link"] for item in pick_sample(rows[::-1], 3, 1)])
        self.assertNotEqual(first, [item["Radar Link"] for item in pick_sample(rows, 3, 2)])

    def test_same_link_or_same_summary_is_taken_once(self):
        rows = [row(1), row(1), row(2, Summary=row(1)["Summary"])]

        self.assertEqual(len(pick_sample(rows, 5, 1)), 1)
        self.assertEqual(len(pick_sample([row(1, Summary=""), row(1, Summary="")], 5, 1)), 1)

    def test_rows_without_a_summary_are_not_taken_for_copies_of_each_other(self):
        self.assertEqual(len(pick_sample([row(1, Summary=""), row(2, Summary="")], 5, 1)), 2)

    def test_row_without_a_radar_link_is_left_out(self):
        self.assertEqual(pick_sample([row(1, **{"Radar Link": " "})], 5, 1), [])



class TestAllRows(unittest.TestCase):

    def test_every_row_with_a_link_is_taken_once_in_sheet_order_without_a_kind(self):
        same = "One employer's overtime suit, filed again under another link by the same firm."
        rows = [row(3, Summary=same), row(1, Summary=same), row(2), row(3, Summary="later copy"),
                row(4, **{"Radar Link": "  "}), row(5, Summary="")]

        taken = all_rows(rows)

        self.assertEqual([(item["Radar Link"], item["kind"]) for item in taken],
                         [("https://radar.example.com/3", None), ("https://radar.example.com/1", None),
                          ("https://radar.example.com/2", None), ("https://radar.example.com/5", None)])
        self.assertEqual(taken[0]["Summary"], same)
        self.assertNotIn("kind", rows[0])


class TestResultsOfTab(unittest.TestCase):

    def entry(self, number: int, row_index: int) -> dict:
        return {"radar_link": f"https://radar.example.com/{number}", "status": "ok",
                "row": {"Case Name": f"Case {number}", "row_index": row_index, "Complaint Link": "old"}}

    def test_only_results_of_rows_in_the_tab_are_kept_in_tab_order(self):
        entries = [self.entry(1, 50), self.entry(2, 60), self.entry(3, 70)]
        rows = [row(3, row_index=2), row(1, row_index=3)]

        found = results_of_tab(entries, rows)

        self.assertEqual([entry["radar_link"][-1] for entry in found], ["3", "1"])

    def test_row_number_is_the_one_in_this_tab_and_the_rest_is_kept(self):
        entries = [self.entry(1, 50)]

        found = results_of_tab(entries, [row(1, row_index=7)])

        self.assertEqual(found[0]["row"], {"Case Name": "Case 1", "row_index": 7, "Complaint Link": "old"})
        self.assertEqual(found[0]["status"], "ok")
        self.assertEqual(entries[0]["row"]["row_index"], 50)

    def test_repeated_blank_and_unscreened_rows_add_nothing(self):
        rows = [row(1, row_index=2), row(1, row_index=3), row(9, row_index=4),
                row(5, row_index=5, **{"Radar Link": " "})]

        found = results_of_tab([self.entry(1, 50)], rows)

        self.assertEqual([entry["row"]["row_index"] for entry in found], [2])

    def test_link_with_spaces_around_it_still_matches(self):
        rows = [row(1, row_index=2, **{"Radar Link": " https://radar.example.com/1 "})]

        self.assertEqual(len(results_of_tab([self.entry(1, 50)], rows)), 1)
