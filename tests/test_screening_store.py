import os
import unittest

from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.screening_store import load_usable_experts

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
DROP_TABLES = "DROP TABLE IF EXISTS hubspot_experts, expert_contacts CASCADE"
INSERT_SQL = (
    "INSERT INTO hubspot_experts (contact_id, first_name, last_name, email, job_title, expert_specialty, "
    "referral_fee, active_retainer, gone_at, expert_bio) "
    "VALUES (%s, %s, 'Expert', 'a@example.com', %s, %s, %s, %s, %s, 'A bio')"
)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestLoadUsableExperts(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=2, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        self.assertIsNone(apply_schema(self.pool)[1])

    def add(self, number, name, title=None, specialty=None, fee=None, retainer=False, gone=None, keys=()):
        with self.pool.connection() as conn:
            conn.execute(INSERT_SQL, (number, name, title, specialty, fee, retainer, gone))
            for key in keys:
                conn.execute("INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, %s)", (key, number))

    def test_only_a_fee_above_zero_or_an_active_retainer_counts(self):
        self.add(1, "Fee", "Toxicology", fee=1000)
        self.add(2, "Zero", "Toxicology", fee=0)
        self.add(3, "None", "Toxicology")
        self.add(4, "Retainer", "Architect", retainer=True)
        self.add(5, "Gone", "Toxicology", fee=1000, retainer=True, gone="2026-12-01")

        experts, error = load_usable_experts(self.pool)

        self.assertIsNone(error)
        self.assertEqual(experts, [
            {"name": "Fee Expert", "title": "Toxicology", "retainer": False, "about": "A bio", "prompts": []},
            {"name": "Retainer Expert", "title": "Architect", "retainer": True, "about": "A bio", "prompts": []},
        ])

    def test_specialty_and_linked_prompts_are_searched_with_the_title(self):
        self.add(1, "Pat", "President", "Human Factors", retainer=True, keys=("pat_expert_aviation", "pat_expert_boats"))

        experts, _error = load_usable_experts(self.pool)

        self.assertEqual(experts[0]["title"], "President | Human Factors | pat_expert_aviation | pat_expert_boats")
        self.assertEqual(experts[0]["prompts"], ["pat_expert_aviation", "pat_expert_boats"])

    def test_database_failure_is_an_error_without_values(self):
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)

        experts, error = load_usable_experts(self.pool)

        self.assertIsNone(experts)
        self.assertEqual(error, "db: load experts: UndefinedTable")
        self.assertIsNone(apply_schema(self.pool)[1])


if __name__ == "__main__":
    unittest.main()
