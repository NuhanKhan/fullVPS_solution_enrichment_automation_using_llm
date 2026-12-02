import unittest

from enrichment.ask_experts import experts_to_ask
from enrichment.config import JEV_FIT_THRESHOLD, MATCH_FULL_PROMPTS

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"
EXPERT_E = "expert-e"
EXPERT_F = "expert-f"
EXPERT_G = "expert-g"
EXPERT_H = "expert-h"


def prediction(expert: str, apart: bool = False) -> dict:
    return {"expert": expert, "fit": "strong_fit", "confidence": 90, "reason": "", "apart": apart}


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

    def test_the_configured_threshold_and_limit(self):
        self.assertEqual(JEV_FIT_THRESHOLD, 0.3)
        # The user's choice 2026-12-01 (was 3): best 5 kept 98.7% of the found strong fits on 8,237 complaints
        self.assertEqual(MATCH_FULL_PROMPTS, 5)


if __name__ == "__main__":
    unittest.main()
