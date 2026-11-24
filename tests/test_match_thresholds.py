import unittest
from unittest.mock import patch

from enrichment.match_thresholds import (
    FIT_THRESHOLDS,
    STRONG_THRESHOLDS,
    case_half,
    format_threshold_table,
    split_halves,
    threshold_table,
)

EXPERT_A = "expert-a"


def case(url: str) -> dict:
    return {"url": url, "summary": "A made-up summary.", "judged": {EXPERT_A: "strong_fit"}}


def urls_by_half(count: int = 2) -> tuple[list[str], list[str]]:
    even = []
    odd = []
    number = 0
    while (len(even) < count or len(odd) < count) and number < 10_000:
        url = f"https://example.com/{number}.pdf"
        if case_half(url) == "even":
            even.append(url)
        else:
            odd.append(url)
        number += 1
    return even[:count], odd[:count]


def entries_for(urls: list[str], probabilities: dict) -> dict:
    values = [probabilities["0"], probabilities["1"], probabilities["2"]]
    return {url: {"scores": {EXPERT_A: values}, "unknown": []} for url in urls}


class TestSplitHalves(unittest.TestCase):

    def test_threshold_halves_do_not_overlap_and_cover_all(self):
        even_urls, odd_urls = urls_by_half(3)
        cases = [case(url) for url in even_urls + odd_urls]

        even, odd = split_halves(cases)

        self.assertEqual({entry["url"] for entry in even} & {entry["url"] for entry in odd}, set())
        self.assertEqual(
            {entry["url"] for entry in even} | {entry["url"] for entry in odd},
            {entry["url"] for entry in cases},
        )
        self.assertEqual(len(even), 3)
        self.assertEqual(len(odd), 3)


class TestThresholdTable(unittest.TestCase):

    def build(self):
        even_urls, odd_urls = urls_by_half(2)
        cases = [case(url) for url in even_urls + odd_urls]
        entries = {}
        entries.update(entries_for(even_urls[:1], {"0": 0.0, "1": 0.2, "2": 0.8}))
        entries.update(entries_for(even_urls[1:], {"0": 0.0, "1": 0.7, "2": 0.3}))
        entries.update(entries_for(odd_urls[:1], {"0": 0.0, "1": 0.2, "2": 0.8}))
        entries.update(entries_for(odd_urls[1:], {"0": 0.5, "1": 0.4, "2": 0.1}))
        return cases, entries

    def test_expert_jev_could_not_score_is_in_no_rate(self):
        even_urls, _ = urls_by_half(1)
        entries = {even_urls[0]: {"scores": {"expert-b": [0.1, 0.2, 0.7]}, "unknown": [EXPERT_A]}}

        table = threshold_table([case(even_urls[0])], entries)

        self.assertEqual(table["rows"][0]["even"]["strong_found"], "0/0 (no rate)")

    def test_apart_expert_takes_no_match_place(self):
        even_urls, _ = urls_by_half(1)
        url = even_urls[0]
        entries = {url: {
            "scores": {"expert-x": [0.1, 0.1, 0.8], EXPERT_A: [0.1, 0.2, 0.7]},
            "unknown": [],
        }}

        with patch("enrichment.match_thresholds.MATCH_APART", {"expert-x": 0.5}):
            table = threshold_table([case(url)], entries, max_matches=1)

        row = next(row for row in table["rows"] if row["fit"] == 0.5 and row["strong"] == 0.5)
        self.assertEqual(row["even"]["predictions_per_case"], "2.00")

    def test_threshold_table_changes_with_the_threshold(self):
        cases, entries = self.build()

        table = threshold_table(cases, entries, max_matches=8)

        rows = {(row["fit"], row["strong"]): row for row in table["rows"]}
        self.assertEqual(len(rows), len(FIT_THRESHOLDS) * len(STRONG_THRESHOLDS))
        loose_fit = rows[(0.1, 0.5)]
        tight_fit = rows[(0.9, 0.5)]
        loose_strong = rows[(0.1, 0.3)]
        tight_strong = rows[(0.1, 0.7)]

        self.assertNotEqual(
            (loose_fit["even"]["predictions_per_case"], loose_fit["odd"]["predictions_per_case"]),
            (tight_fit["even"]["predictions_per_case"], tight_fit["odd"]["predictions_per_case"]),
        )
        self.assertNotEqual(loose_strong["even"]["strong_right"], tight_strong["even"]["strong_right"])

    def test_table_has_a_row_for_every_threshold_pair_with_both_halves(self):
        cases, entries = self.build()

        table = threshold_table(cases, entries, max_matches=8)

        self.assertEqual(table["cases"], len(cases))
        for row in table["rows"]:
            with self.subTest(fit=row["fit"], strong=row["strong"]):
                self.assertIn("even", row)
                self.assertIn("odd", row)
                self.assertEqual(row["even"]["cases"], 2)
                self.assertEqual(row["odd"]["cases"], 2)
        for fit in FIT_THRESHOLDS:
            for strong in STRONG_THRESHOLDS:
                self.assertIn((fit, strong), {(row["fit"], row["strong"]) for row in table["rows"]})

    def test_format_shows_both_halves_side_by_side(self):
        cases, entries = self.build()

        text = format_threshold_table(threshold_table(cases, entries, max_matches=8))

        self.assertIn("even", text)
        self.assertIn("odd", text)
        self.assertIn("0.1", text)
        self.assertIn("0.9", text)


if __name__ == "__main__":
    unittest.main()
