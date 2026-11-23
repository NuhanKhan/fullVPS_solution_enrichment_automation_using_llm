import copy
import unittest

from enrichment.match_baseline import MIN_SCORE, TOP, predict

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"


def profile(specialty: str, accepts: list, rejects: list | None = None) -> dict:
    return {
        "specialty": specialty,
        "group": "engineering",
        "accepts": accepts,
        "rejects": rejects or [],
        "draft": True,
    }


def case(summary: str, nature: str = "personal_injury") -> dict:
    return {"url": "https://example.com/a.pdf", "summary": summary, "nature_of_suit": nature, "judged": {}}


class TestPredict(unittest.TestCase):

    def test_clear_case_ranks_its_expert_first(self):
        profiles = {
            EXPERT_A: profile("Forklift safety", ["forklift tip-over", "industrial equipment"]),
            EXPERT_B: profile("Dog behavior", ["dog bites", "animal handling"]),
        }

        result = predict(case("A worker was injured when a forklift tipped over at the plant."), profiles, MIN_SCORE, TOP)

        self.assertTrue(result)
        self.assertEqual(result[0]["expert"], EXPERT_A)

    def test_word_shared_by_all_profiles_does_not_decide(self):
        profiles = {
            EXPERT_A: profile("Forklift safety", ["injury", "forklift safety", "industrial equipment"]),
            EXPERT_B: profile("Dog behavior", ["injury", "dog bites", "animal handling"]),
        }

        result = predict(case("The plaintiff suffered an injury."), profiles, MIN_SCORE, TOP)

        self.assertEqual(result, [])

    def test_rejected_case_type_scores_lower(self):
        profiles = {
            EXPERT_A: profile("Forklift safety", ["forklift safety", "industrial equipment"], ["medical malpractice"]),
        }

        plain = predict(case("A forklift safety issue caused the accident."), profiles, 0, TOP)
        rejected = predict(
            case("A medical malpractice case involving a forklift safety issue."), profiles, 0, TOP
        )

        self.assertEqual(plain[0]["expert"], EXPERT_A)
        self.assertEqual(rejected[0]["expert"], EXPERT_A)
        self.assertLess(rejected[0]["score"], plain[0]["score"])

    def test_nothing_matches_gives_no_prediction(self):
        profiles = {
            EXPERT_A: profile("Forklift safety", ["forklift safety", "industrial equipment"]),
        }

        result = predict(case("A dog escaped the yard and bit a neighbour."), profiles, MIN_SCORE, TOP)

        self.assertEqual(result, [])

    def test_tie_is_broken_by_expert_key(self):
        same = profile("Forklift safety", ["forklift safety", "industrial equipment"])
        profiles = {EXPERT_B: copy.deepcopy(same), EXPERT_A: copy.deepcopy(same)}

        result = predict(case("A forklift safety issue caused the accident."), profiles, MIN_SCORE, TOP)

        self.assertEqual([entry["expert"] for entry in result], [EXPERT_A, EXPERT_B])
        self.assertEqual(result[0]["score"], result[1]["score"])

    def test_input_is_not_modified(self):
        profiles = {
            EXPERT_A: profile("Forklift safety", ["forklift safety", "industrial equipment"]),
        }
        the_case = case("A forklift safety issue caused the accident.")
        profiles_before = copy.deepcopy(profiles)
        case_before = copy.deepcopy(the_case)

        predict(the_case, profiles, MIN_SCORE, TOP)

        self.assertEqual(profiles, profiles_before)
        self.assertEqual(the_case, case_before)


if __name__ == "__main__":
    unittest.main()
