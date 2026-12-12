import unittest
from pathlib import Path

from enrichment.config import CAMPAIGN_EXPERTS_PATH, PROMPTS_DIR
from enrichment.gate_store import load_campaign_experts


class TestShippedCampaignExperts(unittest.TestCase):
    """The campaign to expert map that the gatekeeper reads in production."""

    def setUp(self):
        mapping, error = load_campaign_experts(CAMPAIGN_EXPERTS_PATH)
        self.assertIsNone(error)
        self.mapping = mapping

    def test_the_shipped_map_names_campaigns(self):
        self.assertGreater(len(self.mapping), 0)

    def test_every_campaign_id_is_a_number(self):
        for campaign_id in self.mapping:
            with self.subTest(campaign_id=campaign_id):
                self.assertTrue(campaign_id.isascii() and campaign_id.isdigit(), campaign_id)

    def test_every_expert_is_a_prompt_key(self):
        experts_dir = Path(PROMPTS_DIR) / "experts"
        for campaign_id, expert in self.mapping.items():
            with self.subTest(campaign_id=campaign_id):
                self.assertTrue((experts_dir / f"{expert}.txt").is_file(), expert)


if __name__ == "__main__":
    unittest.main()
