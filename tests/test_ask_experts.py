import unittest

from enrichment.ask_experts import experts_to_ask
from enrichment.config import (
    JEV_FIT_THRESHOLD,
    MATCH_FULL_PROMPTS,
    MATCH_SURE_CONFIDENCE,
)

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"
EXPERT_E = "expert-e"
EXPERT_F = "expert-f"
EXPERT_G = "expert-g"
EXPERT_H = "expert-h"


def prediction(expert: str, apart: bool = False, confidence: int = 90) -> dict:
    return {"expert": expert, "fit": "strong_fit", "confidence": confidence, "reason": "", "apart": apart}


class TestExpertsToAsk(unittest.TestCase):

    def test_the_first_five_and_every_apart_expert(self):
        predictions = [
            prediction(EXPERT_A),
            prediction(EXPERT_B),
            prediction(EXPERT_C),
            prediction(EXPERT_D),
            prediction(EXPERT_E),
            prediction(EXPERT_F),
            prediction(EXPERT_G, apart=True),
        ]

        self.assertEqual(experts_to_ask(predictions),
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_G])

    def test_a_shorter_list_is_returned_as_it_is(self):
        predictions = [prediction(EXPERT_A), prediction(EXPERT_B)]

        self.assertEqual(experts_to_ask(predictions), [EXPERT_A, EXPERT_B])

    def test_an_apart_expert_inside_the_first_places_is_not_repeated(self):
        predictions = [
            prediction(EXPERT_A),
            prediction(EXPERT_B, apart=True),
            prediction(EXPERT_C),
            prediction(EXPERT_D),
            prediction(EXPERT_E),
            prediction(EXPERT_F),
            prediction(EXPERT_H),
        ]

        # It takes no place from a single expert, wherever it stands in the list
        self.assertEqual(experts_to_ask(predictions),
                         [EXPERT_A, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_F, EXPERT_B])

    def test_the_number_of_full_prompts_is_the_users_choice(self):
        predictions = [prediction(expert) for expert in (EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D)]

        self.assertEqual(experts_to_ask(predictions, top=2), [EXPERT_A, EXPERT_B])
        self.assertEqual(experts_to_ask([], top=2), [])

    def test_a_ranked_expert_past_the_first_five_is_asked_when_the_matchmaker_is_sure(self):
        predictions = [
            prediction(EXPERT_A, confidence=99),
            prediction(EXPERT_B, confidence=99),
            prediction(EXPERT_C, confidence=98),
            prediction(EXPERT_D, confidence=97),
            prediction(EXPERT_E, confidence=96),
            prediction(EXPERT_F, confidence=95),
            prediction(EXPERT_G, confidence=94),
        ]

        # 95 is sure enough, 94 is not
        self.assertEqual(experts_to_ask(predictions),
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_F])

    def test_sure_experts_come_after_the_ranked_ones_and_before_the_apart_ones(self):
        predictions = [
            prediction(EXPERT_A),
            prediction(EXPERT_B),
            prediction(EXPERT_C),
            prediction(EXPERT_D),
            prediction(EXPERT_E),
            prediction(EXPERT_F, confidence=70),
            prediction(EXPERT_G, confidence=99),
            prediction(EXPERT_H, apart=True, confidence=99),
        ]

        # A less sure expert ranked before a sure one does not come in with it
        self.assertEqual(experts_to_ask(predictions),
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_G, EXPERT_H])

    def test_an_apart_expert_is_never_added_twice_however_sure(self):
        predictions = [
            prediction(EXPERT_A, apart=True, confidence=99),
            prediction(EXPERT_B, confidence=99),
        ]

        self.assertEqual(experts_to_ask(predictions), [EXPERT_B, EXPERT_A])

    def test_the_sure_confidence_can_be_given(self):
        predictions = [prediction(expert, confidence=80) for expert in (EXPERT_A, EXPERT_B, EXPERT_C)]

        self.assertEqual(experts_to_ask(predictions, top=1, sure=80), [EXPERT_A, EXPERT_B, EXPERT_C])
        self.assertEqual(experts_to_ask(predictions, top=1, sure=81), [EXPERT_A])

    def test_the_configured_threshold_and_limit(self):
        self.assertEqual(JEV_FIT_THRESHOLD, 0.3)
        # The user's choice 2026-12-01 (was 3): best 5 kept 98.7% of the found strong fits on 8,237 complaints
        self.assertEqual(MATCH_FULL_PROMPTS, 5)
        # The user's choice 2026-12-02: a ranked expert past the first five is asked at 95 or more
        self.assertEqual(MATCH_SURE_CONFIDENCE, 95)



class TestHomeExpert(unittest.TestCase):
    """The expert whose file the complaint came from is always asked (user, 2026-12-13)."""

    def test_home_expert_nobody_predicted_is_asked_last(self):
        predictions = [prediction(EXPERT_A), prediction(EXPERT_B, apart=True)]

        self.assertEqual(experts_to_ask(predictions, home=EXPERT_C), [EXPERT_A, EXPERT_B, EXPERT_C])

    def test_home_expert_already_chosen_is_asked_once_in_its_place(self):
        predictions = [prediction(EXPERT_A), prediction(EXPERT_B), prediction(EXPERT_C)]

        self.assertEqual(experts_to_ask(predictions, home=EXPERT_B), [EXPERT_A, EXPERT_B, EXPERT_C])

    def test_home_expert_ranked_below_the_best_five_is_asked(self):
        predictions = [prediction(expert, confidence=50)
                       for expert in (EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_F, EXPERT_G)]

        self.assertEqual(experts_to_ask(predictions, home=EXPERT_G),
                         [EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D, EXPERT_E, EXPERT_G])

    def test_home_apart_expert_is_asked_once(self):
        predictions = [prediction(EXPERT_A), prediction(EXPERT_H, apart=True)]

        self.assertEqual(experts_to_ask(predictions, home=EXPERT_H), [EXPERT_A, EXPERT_H])

    def test_home_expert_is_asked_when_nobody_was_predicted(self):
        self.assertEqual(experts_to_ask([], home=EXPERT_D), [EXPERT_D])

    def test_no_home_expert_changes_nothing(self):
        predictions = [prediction(EXPERT_A), prediction(EXPERT_B, apart=True)]

        self.assertEqual(experts_to_ask(predictions, home=None), experts_to_ask(predictions))


if __name__ == "__main__":
    unittest.main()
