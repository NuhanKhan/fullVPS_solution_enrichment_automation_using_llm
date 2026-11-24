import random
import unittest

from enrichment.match_sample import sample_cases

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"


def case(url: str, judged: dict) -> dict:
    return {"url": url, "summary": "A made-up summary.", "judged": judged}


def urls(sample: list[dict]) -> list[str]:
    return [entry["url"] for entry in sample]


def many_cases(count: int, expert: str = EXPERT_A, fit: str = "strong_fit") -> list[dict]:
    return [case(f"https://example.com/{number}.pdf", {expert: fit}) for number in range(count)]


class TestSampleCases(unittest.TestCase):

    def test_same_seed_same_cases_in_any_order(self):
        cases = many_cases(10)
        shuffled = list(cases)
        random.Random(7).shuffle(shuffled)

        first, _ = sample_cases(cases, 2, 1)
        second, _ = sample_cases(shuffled, 2, 1)

        self.assertEqual(urls(first), urls(second))
        self.assertEqual(len(first), 2)

    def test_other_seed_other_cases(self):
        cases = many_cases(10)

        first, _ = sample_cases(cases, 1, 1)
        second, _ = sample_cases(cases, 1, 2)

        self.assertNotEqual(urls(first), urls(second))

    def test_never_more_than_n_per_expert_and_fit(self):
        cases = [
            case("https://example.com/a.pdf", {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"}),
            case("https://example.com/b.pdf", {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"}),
            case("https://example.com/c.pdf", {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"}),
            case("https://example.com/d.pdf", {EXPERT_A: "possible_fit", EXPERT_C: "not_fit"}),
            case("https://example.com/e.pdf", {EXPERT_A: "possible_fit", EXPERT_C: "not_fit"}),
            case("https://example.com/f.pdf", {EXPERT_A: "not_fit", EXPERT_C: "not_fit"}),
        ]

        sample, _ = sample_cases(cases, 2, 1)

        counts = {}
        for entry in sample:
            for expert, fit in entry["judged"].items():
                counts[(expert, fit)] = counts.get((expert, fit), 0) + 1
        for pair, count in counts.items():
            with self.subTest(pair=pair):
                self.assertLessEqual(count, 2)

    def test_case_chosen_twice_is_asked_once(self):
        cases = [case("https://example.com/a.pdf", {EXPERT_A: "strong_fit", EXPERT_B: "possible_fit"})]

        sample, _ = sample_cases(cases, 1, 1)

        self.assertEqual(urls(sample), ["https://example.com/a.pdf"])

    def test_short_experts_are_listed(self):
        cases = [case("https://example.com/a.pdf", {EXPERT_A: "strong_fit"})]

        _, short_experts = sample_cases(cases, 2, 1)

        self.assertIn(EXPERT_A, short_experts)
        self.assertEqual(short_experts[EXPERT_A]["strong_fit"], 1)
        self.assertEqual(short_experts[EXPERT_A]["possible_fit"], 0)
        self.assertEqual(short_experts[EXPERT_A]["not_fit"], 0)


if __name__ == "__main__":
    unittest.main()
