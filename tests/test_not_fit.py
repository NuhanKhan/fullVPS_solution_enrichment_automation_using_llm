import unittest

from enrichment.not_fit import NOT_FIT_COLUMNS, not_fit_table, split_not_fit

RULES = {
    "default": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
    "wound_expert": {"field": "case_fit", "values": ["qualified", "requires_manual_review"]},
    "air_expert": {"all_named": True},
}


def row(index: int, expert: str, last_name: str = "Lee", **fields) -> dict:
    return {"row_index": index, "expert": expert, "attorney_last_name": last_name,
            "pdf_url": f"https://example.com/{index}.pdf", "case_name_short": f"Case {index}", **fields}


class TestSplitNotFit(unittest.TestCase):

    def experts(self, rows: list[dict]) -> tuple[list[str], list[str]]:
        kept, moved = split_not_fit(rows, RULES)
        return [item["expert"] for item in kept], [item["expert"] for item in moved]

    def test_only_a_clear_no_is_moved(self):
        rows = [row(2, "a", expert_fit="strong_fit"), row(2, "b", expert_fit="possible_fit"),
                row(2, "c", expert_fit="requires_manual_review"), row(2, "d", expert_fit=" Not_Fit ")]

        self.assertEqual(self.experts(rows), (["a", "b", "c"], ["d"]))

    def test_an_expert_without_a_verdict_stays(self):
        self.assertEqual(self.experts([row(2, "Ann Lee"), row(2, "air_expert", expert_fit=None)]),
                         (["Ann Lee", "air_expert"], []))

    def test_an_expert_with_an_own_fit_field_is_judged_by_that_field(self):
        rows = [row(2, "wound_expert", case_fit="not_qualified"), row(3, "wound_expert", case_fit="qualified")]

        kept, moved = split_not_fit(rows, RULES)

        self.assertEqual(([item["row_index"] for item in kept], [item["row_index"] for item in moved]), ([3], [2]))

    def test_a_failed_row_is_moved(self):
        rows = [row(2, "", extract_error="llm: x"), row(3, "", download_error="download: 404")]

        self.assertEqual(self.experts(rows), ([], ["", ""]))


class TestNotFitTable(unittest.TestCase):

    def table(self, rows: list[dict], names: dict | None = None, case_names: dict | None = None) -> list[dict]:
        header, values = not_fit_table(rows, RULES, names or {}, case_names or {})
        self.assertEqual(header, NOT_FIT_COLUMNS)
        return [dict(zip(header, value, strict=True)) for value in values]

    def test_one_row_per_case_and_expert_with_the_reason_and_who_fits(self):
        rows = [
            row(2, "land_expert", "Lee", expert_fit="not_fit", fit_reason="Not land use.", summary="S"),
            row(2, "land_expert", "Ray", expert_fit="not_fit", fit_reason="Not land use.", summary="S"),
            row(2, "Ann Lee", "Lee", match_fit="strong_fit"), row(2, "Ann Lee", "Ray", match_fit="strong_fit"),
            row(2, "b", expert_fit="possible_fit", match_fit="strong_fit"),
        ]

        found = self.table(rows, names={"land_expert": "Phil S", "b": "Bo Ray"})

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["expert"], "Phil S")
        self.assertEqual(found[0]["result"], "not a fit")
        self.assertEqual(found[0]["why_not"], "Not land use.")
        self.assertEqual(found[0]["experts_who_fit"], "Ann Lee (strong), Bo Ray (possible)")
        self.assertEqual(found[0]["complaint_link"], "https://example.com/2.pdf")

    def test_a_case_nobody_fits_comes_first_and_says_so(self):
        rows = [row(2, "a", expert_fit="not_fit"), row(2, "b", expert_fit="strong_fit"),
                row(3, "a", expert_fit="not_fit")]

        found = self.table(rows)

        self.assertEqual([(item["row_index"], item["experts_who_fit"]) for item in found],
                         [(3, "nobody"), (2, "b (strong)")])

    def test_an_unread_case_says_why_and_takes_its_name_from_the_sheet(self):
        found = self.table([row(4, "", case_name_short="", extract_error="llm: too long")], case_names={4: "Ray v Lee"})

        self.assertEqual((found[0]["result"], found[0]["why_not"], found[0]["case_name"]),
                         ("could not be read", "llm: too long", "Ray v Lee"))

    def test_a_download_error_is_a_reason_too(self):
        self.assertEqual(self.table([row(4, "", download_error="download: 404")])[0]["why_not"], "download: 404")

    def test_a_suffixed_case_name_is_used(self):
        found = self.table([row(4, "a", case_name_short="", case_name_short_carl="Ray v Lee", expert_fit="not_fit")])

        self.assertEqual(found[0]["case_name"], "Ray v Lee")

    def test_nothing_moved_gives_no_rows(self):
        self.assertEqual(self.table([row(2, "a", expert_fit="strong_fit")]), [])


if __name__ == "__main__":
    unittest.main()
