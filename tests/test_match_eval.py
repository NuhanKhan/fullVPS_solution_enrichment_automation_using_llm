import unittest

from enrichment.match_eval import evaluate, format_report

URL_A = "https://example.com/a.pdf"
URL_B = "https://example.com/b.pdf"
EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_X = "expert-x"
EXPERT_Y = "expert-y"


def case(url: str, judged: dict) -> dict:
    return {
        "url": url,
        "summary": "A made-up summary.",
        "nature_of_suit": "personal_injury",
        "judged": judged,
    }


def prediction(expert: str, fit: str) -> dict:
    return {"expert": expert, "fit": fit}


class TestEvaluate(unittest.TestCase):

    def test_perfect_predictions_score_full(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_A, "possible_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["strong_found"]["count"], 1)
        self.assertEqual(overall["strong_found"]["total"], 1)
        self.assertEqual(overall["strong_found"]["rate"], 1.0)
        self.assertEqual(overall["possible_found"]["rate"], 1.0)
        self.assertEqual(overall["right_matches"]["count"], 2)
        self.assertEqual(overall["right_matches"]["total"], 2)
        self.assertEqual(overall["not_fit_passed_over"]["rate"], 1.0)
        self.assertEqual(overall["unchecked_predictions"], 0)
        self.assertEqual(overall["rank_first"]["rate"], 1.0)
        self.assertEqual(overall["rank_first_three"]["rate"], 1.0)

    def test_missed_strong_case_lowers_strong_found_only(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit"})]

        result = evaluate(cases, {})
        overall = result["overall"]

        self.assertEqual(overall["strong_found"]["count"], 0)
        self.assertEqual(overall["strong_found"]["total"], 1)
        self.assertEqual(overall["strong_found"]["rate"], 0.0)
        self.assertEqual(overall["right_matches"]["count"], 0)
        self.assertIsNone(overall["right_matches"]["rate"])

    def test_wrong_match_lowers_right_matches(self):
        cases = [case(URL_A, {EXPERT_A: "not_fit", EXPERT_B: "strong_fit"})]
        predictions = {
            URL_A: [prediction(EXPERT_A, "possible_fit"), prediction(EXPERT_B, "strong_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["right_matches"]["count"], 1)
        self.assertEqual(overall["right_matches"]["total"], 2)
        self.assertEqual(overall["right_matches"]["rate"], 0.5)
        self.assertEqual(overall["not_fit_passed_over"]["count"], 0)
        self.assertEqual(overall["not_fit_passed_over"]["total"], 1)

    def test_unjudged_expert_counts_in_no_rate(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit"})]
        predictions = {
            URL_A: [prediction(EXPERT_X, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["unchecked_predictions"], 1)
        self.assertEqual(overall["right_matches"]["count"], 1)
        self.assertEqual(overall["right_matches"]["total"], 1)
        self.assertEqual(overall["strong_found"]["rate"], 1.0)

    def test_rate_is_none_when_nothing_to_count(self):
        result = evaluate([], {})
        overall = result["overall"]

        self.assertEqual(overall["unchecked_predictions"], 0)
        for name in (
            "strong_found",
            "possible_found",
            "right_matches",
            "not_fit_passed_over",
            "rank_first",
            "rank_first_three",
        ):
            with self.subTest(name=name):
                self.assertEqual(overall[name]["count"], 0)
                self.assertEqual(overall[name]["total"], 0)
                self.assertIsNone(overall[name]["rate"])

    def test_rank_counts_first_and_first_three(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit"})]
        predictions = {
            URL_A: [
                prediction(EXPERT_X, "possible_fit"),
                prediction(EXPERT_Y, "possible_fit"),
                prediction(EXPERT_A, "strong_fit"),
            ],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["rank_first"]["count"], 0)
        self.assertEqual(overall["rank_first"]["total"], 1)
        self.assertEqual(overall["rank_first"]["rate"], 0.0)
        self.assertEqual(overall["rank_first_three"]["count"], 1)
        self.assertEqual(overall["rank_first_three"]["total"], 1)
        self.assertEqual(overall["rank_first_three"]["rate"], 1.0)

    def test_per_expert_numbers_add_up_to_the_overall_numbers(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit", EXPERT_B: "strong_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_B, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_X, "possible_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        for name in (
            "strong_found",
            "possible_found",
            "right_matches",
            "not_fit_passed_over",
            "rank_first",
            "rank_first_three",
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    sum(stats[name]["count"] for stats in result["per_expert"].values()),
                    overall[name]["count"],
                )
                self.assertEqual(
                    sum(stats[name]["total"] for stats in result["per_expert"].values()),
                    overall[name]["total"],
                )
        self.assertEqual(
            sum(stats["unchecked_predictions"] for stats in result["per_expert"].values()),
            overall["unchecked_predictions"],
        )

    def test_url_without_prediction_counts_as_no_match(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit"}),
            case(URL_B, {EXPERT_A: "not_fit"}),
        ]

        result = evaluate(cases, {URL_B: []})
        overall = result["overall"]

        self.assertEqual(overall["strong_found"]["count"], 0)
        self.assertEqual(overall["strong_found"]["total"], 1)
        self.assertEqual(overall["not_fit_passed_over"]["count"], 1)
        self.assertEqual(overall["not_fit_passed_over"]["total"], 1)

    def test_strong_right_counts_possible_as_right(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"})]
        predictions = {
            URL_A: [prediction(EXPERT_A, "strong_fit"), prediction(EXPERT_B, "strong_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["strong_right"]["count"], 2)
        self.assertEqual(overall["strong_right"]["total"], 2)
        self.assertEqual(overall["strong_right"]["rate"], 1.0)

    def test_strong_exact_counts_only_strong(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"})]
        predictions = {
            URL_A: [prediction(EXPERT_A, "strong_fit"), prediction(EXPERT_B, "strong_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["strong_exact"]["count"], 1)
        self.assertEqual(overall["strong_exact"]["total"], 2)
        self.assertEqual(overall["strong_exact"]["rate"], 0.5)

    def test_unjudged_strong_prediction_is_in_no_rate(self):
        cases = [case(URL_A, {EXPERT_A: "possible_fit"})]
        predictions = {URL_A: [prediction(EXPERT_X, "strong_fit")]}

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["strong_right"]["count"], 0)
        self.assertEqual(overall["strong_right"]["total"], 0)
        self.assertIsNone(overall["strong_right"]["rate"])
        self.assertEqual(overall["strong_exact"]["total"], 0)
        self.assertEqual(overall["unchecked_predictions"], 1)

    def test_unknown_expert_counts_in_no_rate(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"})]
        predictions = {URL_A: [prediction(EXPERT_A, "strong_fit")]}

        result = evaluate(cases, predictions, {URL_A: [EXPERT_B]})
        overall = result["overall"]

        self.assertEqual(overall["possible_found"]["total"], 0)
        self.assertEqual(overall["possible_found"]["count"], 0)
        self.assertEqual(overall["strong_found"]["total"], 1)
        self.assertEqual(overall["strong_found"]["count"], 1)
        self.assertEqual(overall["right_matches"]["total"], 1)

    def test_old_calls_give_the_old_numbers(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit", EXPERT_B: "strong_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_B, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_X, "possible_fit")],
        }

        old = evaluate(cases, predictions)
        with_empty_unknown = evaluate(cases, predictions, {})

        self.assertEqual(old, with_empty_unknown)
        self.assertEqual(old["overall"]["possible_found"]["total"], 1)
        self.assertEqual(old["overall"]["possible_found"]["count"], 0)

    def test_rank_skips_apart_entries_for_every_engine(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit"})]
        jev_predictions = {
            URL_A: [
                {**prediction(EXPERT_X, "possible_fit"), "apart": True},
                prediction(EXPERT_A, "strong_fit"),
            ],
        }
        deepseek_predictions = {
            URL_A: [prediction(EXPERT_X, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
        }

        for name, predictions in (("jev", jev_predictions), ("deepseek", deepseek_predictions)):
            with self.subTest(engine=name):
                overall = evaluate(cases, predictions, apart=(EXPERT_X,))["overall"]
                self.assertEqual(overall["rank_first"]["count"], 1)
                self.assertEqual(overall["rank_first"]["total"], 1)
                self.assertEqual(overall["rank_first_two"]["count"], 1)
                self.assertEqual(overall["rank_first_three"]["count"], 1)

    def test_apart_pair_counts_in_no_rank(self):
        cases = [case(URL_A, {EXPERT_X: "strong_fit", EXPERT_A: "strong_fit"})]
        predictions = {
            URL_A: [
                {**prediction(EXPERT_X, "strong_fit"), "apart": True},
                prediction(EXPERT_A, "strong_fit"),
            ],
        }

        overall = evaluate(cases, predictions, apart=(EXPERT_X,))["overall"]

        self.assertEqual(overall["rank_first"]["count"], 1)
        self.assertEqual(overall["rank_first"]["total"], 1)
        self.assertEqual(overall["rank_first_two"]["total"], 1)
        self.assertEqual(overall["rank_first_three"]["total"], 1)
        self.assertEqual(overall["strong_found"]["count"], 2)
        self.assertEqual(overall["strong_found"]["total"], 2)
        self.assertEqual(overall["right_matches"]["count"], 2)
        self.assertEqual(overall["right_matches"]["total"], 2)

    def test_rank_first_two(self):
        cases = [case(URL_A, {EXPERT_A: "strong_fit"})]
        predictions = {
            URL_A: [prediction(EXPERT_X, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
        }

        overall = evaluate(cases, predictions)["overall"]

        self.assertEqual(overall["rank_first"]["count"], 0)
        self.assertEqual(overall["rank_first_two"]["count"], 1)
        self.assertEqual(overall["rank_first_three"]["count"], 1)

        third = {URL_A: [
            prediction(EXPERT_X, "possible_fit"),
            prediction(EXPERT_Y, "possible_fit"),
            prediction(EXPERT_A, "strong_fit"),
        ]}
        overall = evaluate(cases, third)["overall"]

        self.assertEqual(overall["rank_first_two"]["count"], 0)
        self.assertEqual(overall["rank_first_three"]["count"], 1)

    def test_old_numbers_without_apart(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit", EXPERT_B: "strong_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_B, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_X, "possible_fit")],
        }

        old = evaluate(cases, predictions)
        with_empty_apart = evaluate(cases, predictions, apart=())

        self.assertEqual(old, with_empty_apart)
        for name in (
            "strong_found",
            "possible_found",
            "right_matches",
            "not_fit_passed_over",
            "strong_right",
            "strong_exact",
            "rank_first",
            "rank_first_three",
        ):
            with self.subTest(name=name):
                self.assertEqual(old["overall"][name], with_empty_apart["overall"][name])

    def test_existing_numbers_do_not_change(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit", EXPERT_B: "strong_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_B, "possible_fit"), prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_X, "possible_fit")],
        }

        result = evaluate(cases, predictions)
        overall = result["overall"]

        self.assertEqual(overall["strong_found"]["count"], 1)
        self.assertEqual(overall["strong_found"]["total"], 2)
        self.assertEqual(overall["possible_found"]["count"], 0)
        self.assertEqual(overall["possible_found"]["total"], 1)
        self.assertEqual(overall["right_matches"]["count"], 1)
        self.assertEqual(overall["right_matches"]["total"], 2)
        self.assertEqual(overall["not_fit_passed_over"]["count"], 0)
        self.assertEqual(overall["not_fit_passed_over"]["total"], 1)
        self.assertEqual(overall["rank_first"]["count"], 0)
        self.assertEqual(overall["rank_first"]["total"], 1)
        self.assertEqual(overall["rank_first_three"]["count"], 1)
        self.assertEqual(overall["rank_first_three"]["total"], 1)
        self.assertEqual(overall["unchecked_predictions"], 1)
        self.assertEqual(overall["strong_right"]["count"], 1)
        self.assertEqual(overall["strong_right"]["total"], 1)
        self.assertEqual(overall["strong_exact"]["count"], 1)
        self.assertEqual(overall["strong_exact"]["total"], 1)
        self.assertEqual(overall["cases_with_no_prediction"], 0)
        self.assertEqual(overall["average_predictions"], 1.5)


class TestFormatReport(unittest.TestCase):

    def test_report_shows_counts_next_to_rates(self):
        cases = [
            case(URL_A, {EXPERT_A: "strong_fit", EXPERT_B: "not_fit"}),
            case(URL_B, {EXPERT_A: "possible_fit"}),
        ]
        predictions = {
            URL_A: [prediction(EXPERT_A, "strong_fit")],
            URL_B: [prediction(EXPERT_A, "possible_fit")],
        }

        report = format_report(evaluate(cases, predictions))

        self.assertIn("Cases: 2", report)
        self.assertIn("1/1", report)
        self.assertIn("100.0%", report)
        self.assertIn(EXPERT_A, report)


if __name__ == "__main__":
    unittest.main()
