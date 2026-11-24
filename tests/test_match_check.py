import unittest

from enrichment.match_check import (
    build_check_report,
    choose_pairs,
    format_check_report,
    plan_pairs,
)

URL_A = "https://example.com/a.pdf"
URL_B = "https://example.com/b.pdf"
EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"


def raw(scores: dict) -> dict:
    return {"scores": scores, "unknown": []}


def settings(**overrides) -> dict:
    base = {
        "seed": 1,
        "per_expert": 2,
        "totals": {"strong": 10, "possible": 10, "below": 10},
        "fit_threshold": 0.5,
        "strong_threshold": 0.5,
        "below_min": 0.1,
        "fit_fields": {
            EXPERT_A: "expert_fit",
            EXPERT_B: "expert_fit",
            EXPERT_C: "expert_fit",
            EXPERT_D: "expert_fit",
        },
    }
    base.update(overrides)
    return base


def pair_keys(pairs: list[dict]) -> set[tuple[str, str]]:
    return {(pair["url"], pair["expert"]) for pair in pairs}


class TestChoosePairs(unittest.TestCase):

    def test_judged_pair_is_never_chosen(self):
        entries = {URL_A: raw({EXPERT_A: [0.1, 0.2, 0.7]})}
        judged = {URL_A: {EXPERT_A: "strong_fit"}}

        pairs = choose_pairs(entries, judged, {URL_A}, settings())

        self.assertEqual(pairs, [])

    def test_bands(self):
        entries = {
            URL_A: raw({
                EXPERT_A: [0.0, 0.1, 0.9],
                EXPERT_B: [0.2, 0.4, 0.1],
                EXPERT_C: [0.5, 0.3, 0.1],
                EXPERT_D: [0.95, 0.03, 0.02],
            }),
        }

        pairs = choose_pairs(entries, {}, {URL_A}, settings())

        self.assertEqual({pair["expert"]: pair["band"] for pair in pairs}, {
            EXPERT_A: "strong",
            EXPERT_B: "possible",
            EXPERT_C: "below",
        })
        self.assertNotIn(EXPERT_D, {pair["expert"] for pair in pairs})

    def test_expert_without_a_fit_label_is_counted_not_chosen(self):
        entries = {URL_A: raw({EXPERT_A: [0.1, 0.2, 0.7]})}
        fit_fields = {EXPERT_A: None}

        plan = plan_pairs(entries, {}, {URL_A}, settings(fit_fields=fit_fields))

        self.assertEqual(plan["pairs"], [])
        self.assertEqual(plan["cannot_check"], {EXPERT_A: 1})

    def test_unusable_url_is_left_out(self):
        entries = {URL_A: raw({EXPERT_A: [0.1, 0.2, 0.7]})}

        plan = plan_pairs(entries, {}, set(), settings())

        self.assertEqual(plan["pairs"], [])
        self.assertEqual(plan["unusable_urls"], 1)

    def test_no_expert_fills_a_band(self):
        entries = {}
        for index in range(10):
            entries[f"https://example.com/{index}.pdf"] = raw({
                EXPERT_A: [0.1, 0.2, 0.7],
                EXPERT_B: [0.1, 0.2, 0.7],
            })
        usable = set(entries)

        plan = plan_pairs(entries, {}, usable, settings(per_expert=2, totals={"strong": 10}))

        for expert in (EXPERT_A, EXPERT_B):
            with self.subTest(expert=expert):
                self.assertEqual(plan["per_band_expert"]["strong"][expert], 2)
        self.assertEqual(len(plan["pairs"]), 4)

    def test_same_input_same_pairs_in_any_order(self):
        entries = {
            URL_A: raw({EXPERT_A: [0.1, 0.2, 0.7], EXPERT_B: [0.1, 0.2, 0.7]}),
            URL_B: raw({EXPERT_A: [0.1, 0.2, 0.7], EXPERT_B: [0.1, 0.2, 0.7]}),
        }
        reversed_entries = {URL_B: entries[URL_B], URL_A: entries[URL_A]}
        judged = {URL_A: {EXPERT_C: "not_fit"}}
        reversed_judged = {URL_A: {EXPERT_C: "not_fit"}}

        first = choose_pairs(entries, judged, {URL_A, URL_B}, settings())
        second = choose_pairs(reversed_entries, reversed_judged, {URL_B, URL_A}, settings())

        self.assertEqual(first, second)

    def test_other_check_seed_other_pairs(self):
        entries = {}
        for index in range(20):
            entries[f"https://example.com/{index}.pdf"] = raw({EXPERT_A: [0.1, 0.2, 0.7]})
        usable = set(entries)
        narrow = {"strong": 5, "possible": 0, "below": 0}

        first = choose_pairs(entries, {}, usable, settings(seed=1, per_expert=20, totals=narrow))
        second = choose_pairs(entries, {}, usable, settings(seed=2, per_expert=20, totals=narrow))

        self.assertEqual(len(first), 5)
        self.assertEqual(len(second), 5)
        self.assertNotEqual(pair_keys(first), pair_keys(second))

    def test_totals_per_band(self):
        entries = {}
        for index in range(10):
            entries[f"https://example.com/{index}.pdf"] = raw({
                EXPERT_A: [0.1, 0.2, 0.7],
                EXPERT_B: [0.1, 0.2, 0.7],
            })
        usable = set(entries)

        plan = plan_pairs(entries, {}, usable, settings(
            per_expert=10, totals={"strong": 3, "possible": 0, "below": 0},
        ))

        self.assertEqual(len(plan["pairs"]), 3)
        self.assertEqual(plan["per_band_expert"]["strong"][EXPERT_A], 2)
        self.assertEqual(plan["per_band_expert"]["strong"][EXPERT_B], 1)


class TestCheckReport(unittest.TestCase):

    def pair(self, expert: str, band: str) -> dict:
        return {
            "url": URL_A,
            "expert": expert,
            "band": band,
            "p0": 0.1,
            "p1": 0.2,
            "p2": 0.7,
        }

    def test_report_counts_per_band_and_expert(self):
        pairs = [
            self.pair(EXPERT_A, "strong"),
            self.pair(EXPERT_B, "strong"),
            self.pair(EXPERT_C, "possible"),
            self.pair(EXPERT_D, "below"),
        ]
        extracts = {
            (URL_A, EXPERT_A): {"expert_fit": "strong_fit", "fit_reason": "fits", "summary": "S"},
            (URL_A, EXPERT_B): {"expert_fit": "not_fit", "fit_reason": "no", "summary": "S"},
            (URL_A, EXPERT_C): {"expert_fit": "possible_fit", "fit_reason": "part", "summary": "S"},
            (URL_A, EXPERT_D): {"expert_fit": "strong_fit", "fit_reason": "yes", "summary": "S"},
        }
        scales = {}

        report = build_check_report(pairs, extracts, scales)

        self.assertEqual(report["bands"]["strong"]["outcomes"],
                         {"strong_fit": 1, "possible_fit": 0, "not_fit": 1, "failed": 0})
        self.assertEqual(report["bands"]["strong"]["fit_at_all"],
                         {"count": 1, "total": 2, "rate": 0.5})
        self.assertEqual(report["bands"]["possible"]["outcomes"]["possible_fit"], 1)
        self.assertEqual(report["bands"]["below"]["outcomes"]["strong_fit"], 1)
        self.assertEqual(report["per_band_expert"]["strong"][EXPERT_A]["strong_fit"], 1)

    def test_report_uses_the_experts_own_scale(self):
        pairs = [self.pair(EXPERT_A, "strong")]
        extracts = {
            (URL_A, EXPERT_A): {"fit_level": "strong", "fit_reason": "fits", "summary": "S"},
        }
        scales = {
            EXPERT_A: {
                "field": "fit_level",
                "strong_fit": ["strong"],
                "possible_fit": ["possible"],
                "not_fit": ["no"],
            },
        }

        report = build_check_report(pairs, extracts, scales)

        self.assertEqual(report["bands"]["strong"]["outcomes"]["strong_fit"], 1)

    def test_failed_pair_is_reported_as_failed(self):
        pairs = [self.pair(EXPERT_A, "strong"), self.pair(EXPERT_B, "strong")]
        extracts = {(URL_A, EXPERT_A): {"expert_fit": "strong_fit", "summary": "S"}}

        report = build_check_report(pairs, extracts, {})

        self.assertEqual(report["bands"]["strong"]["outcomes"]["failed"], 1)
        self.assertEqual(report["bands"]["strong"]["fit_at_all"]["total"], 1)

    def test_wrong_pairs_are_only_the_wrong_ones(self):
        pairs = [
            self.pair(EXPERT_A, "strong"),
            self.pair(EXPERT_B, "strong"),
            self.pair(EXPERT_C, "below"),
            self.pair(EXPERT_D, "below"),
        ]
        extracts = {
            (URL_A, EXPERT_A): {"expert_fit": "strong_fit", "fit_reason": "fits", "summary": "S"},
            (URL_A, EXPERT_B): {"expert_fit": "not_fit", "fit_reason": "no", "summary": "S"},
            (URL_A, EXPERT_C): {"expert_fit": "possible_fit", "fit_reason": "part", "summary": "S"},
            (URL_A, EXPERT_D): {"expert_fit": "not_fit", "fit_reason": "no", "summary": "S"},
        }

        report = build_check_report(pairs, extracts, {})

        self.assertEqual([row["expert"] for row in report["wrong"]], [EXPERT_B, EXPERT_C])
        self.assertEqual(report["wrong"][0]["judged_fit"], "not_fit")
        self.assertEqual(report["wrong"][0]["fit_reason"], "no")
        self.assertEqual(report["wrong"][0]["summary"], "S")

    def test_report_text_holds_counts_and_expert_keys_only(self):
        pairs = [self.pair(EXPERT_A, "strong")]
        extracts = {
            (URL_A, EXPERT_A): {"expert_fit": "strong_fit", "fit_reason": "SECRET_REASON",
                                "summary": "SECRET_SUMMARY"},
        }

        text = format_check_report(build_check_report(pairs, extracts, {}))

        self.assertIn(EXPERT_A, text)
        self.assertIn("strong_fit 1", text)
        self.assertNotIn("SECRET_REASON", text)
        self.assertNotIn("SECRET_SUMMARY", text)
        self.assertNotIn(URL_A, text)


if __name__ == "__main__":
    unittest.main()
