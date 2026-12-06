import os
import unittest
from datetime import UTC, datetime
from decimal import Decimal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import InsufficientPrivilege
from psycopg_pool import ConnectionPool

from enrichment.config import HUBSPOT_EXPERT_PROPERTIES
from enrichment.db import apply_schema
from enrichment.grafana_reader import ensure_reader
from enrichment.hubspot_copy import copy_experts, save_experts
from enrichment.hubspot_parse import expert_row

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, hubspot_experts, "
    "smartlead_emails, smartlead_leads, smartlead_progress, smartlead_campaigns, "
    "smartlead_categories, job_steps, jobs, runs, ocr_texts, extracts, matches, readings, "
    "reading_lookups, match_checks, tool_costs CASCADE"
)

TEST_ROLE = "grafana_reader_hubspot_test"
TEST_PASSWORD = "hubspot-reader-password"


def make_properties(contact_id: str, **overrides) -> dict:
    values = {name: None for name in HUBSPOT_EXPERT_PROPERTIES}
    values.update({
        "hs_object_id": contact_id,
        "firstname": "Ada",
        "lastname": "Lovelace",
        "email": "ada@example.com",
        "attorney_type": "corporate",
        "expert_bio": "board certified",
        "hourly_rate": "350",
    })
    values.update(overrides)
    return values


def expert_record(contact_id: int, created_at: str = "2026-01-02T03:04:05Z",
                  updated_at: str = "2026-01-03T04:05:06Z", **overrides) -> dict:
    return {
        "id": str(contact_id),
        "properties": make_properties(str(contact_id), **overrides),
        "createdAt": created_at,
        "updatedAt": updated_at,
        "archived": False,
    }


def unreadable_record(contact_id: int) -> dict:
    return {
        "id": str(contact_id),
        "createdAt": "2026-01-02T03:04:05Z",
        "updatedAt": "2026-01-03T04:05:06Z",
    }


def payload(records: list[dict], total: int | None = None,
            after: str | None = None) -> dict:
    result = {
        "total": str(total if total is not None else len(records)),
        "results": records,
    }
    if after is not None:
        result["paging"] = {"next": {"after": after}}
    return result


class FakeHubspot:
    """A HubSpot API that serves the property list and search pages from memory.

    The expert search and the retainer search each get their own pages, told apart by the
    property they filter on. With no retainer pages given, the retainer search finds nobody.
    """

    def __init__(self, pages: list[dict], property_results: list[dict] | None = None,
                 retainer_pages: list[dict] | None = None):
        self.pages = list(pages)
        if property_results is None:
            property_results = [{"name": name} for name in HUBSPOT_EXPERT_PROPERTIES]
        self.property_results = property_results
        if retainer_pages is None:
            retainer_pages = [payload([])]
        self.retainer_pages = list(retainer_pages)
        self.requested_after = []
        self.retainer_after = []

    def properties(self):
        return self.property_results, None

    def search(self, body: dict):
        names = {item["propertyName"] for group in body["filterGroups"] for item in group["filters"]}
        if "active_retainer" in names:
            self.retainer_after.append(body.get("after"))
            return self.retainer_pages.pop(0), None
        self.requested_after.append(body.get("after"))
        return self.pages.pop(0), None


def url_for_role(url: str, role: str, password: str) -> str:
    params = conninfo_to_dict(url)
    params["user"] = role
    params["password"] = password
    return make_conninfo(**params)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestCopy(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def count(self, table: str) -> int:
        with self.pool.connection() as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def rows(self) -> dict[int, dict]:
        with self.pool.connection() as conn:
            cursor = conn.execute("SELECT * FROM hubspot_experts ORDER BY contact_id")
            names = [column.name for column in cursor.description]
            return {row[0]: dict(zip(names, row)) for row in cursor.fetchall()}

    def test_copies_two_pages(self):
        client = FakeHubspot([
            payload([expert_record(1), expert_record(2)], total=3, after="2"),
            payload([expert_record(3)], total=3),
        ])

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(client.requested_after, [None, "2"])
        self.assertEqual(self.count("hubspot_experts"), 3)
        self.assertEqual(client.retainer_after, [None])
        self.assertEqual(summary, {
            "read": 3, "stored": 3, "new": 3, "updated": 0, "gone": 0,
            "skipped": 0, "bad_numbers": 0, "retainers": 0,
        })

    def test_missing_property_stops_before_the_search(self):
        missing = [{"name": name} for name in HUBSPOT_EXPERT_PROPERTIES if name != "cv"]
        client = FakeHubspot([payload([expert_record(1)])], property_results=missing)

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: property cv not found")
        self.assertEqual(client.requested_after, [])
        self.assertEqual(client.retainer_after, [])
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_too_many_matches_stops_before_writing(self):
        client = FakeHubspot([payload([expert_record(1)], total=9500, after="1")])

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: experts: 9500 matches, more than the search can page through")
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_short_read_writes_nothing(self):
        client = FakeHubspot([payload([expert_record(1), expert_record(2)], total=5)])

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: experts: read 2 of 5")
        self.assertEqual(client.retainer_after, [])
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_same_contact_on_two_pages_does_not_hide_a_missing_one(self):
        client = FakeHubspot([
            payload([expert_record(1), expert_record(2)], total=3, after="2"),
            payload([expert_record(2)], total=3),
        ])

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: experts: read 2 of 3")
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_retainer_with_no_other_sign_is_copied(self):
        retainer = expert_record(3, attorney_type=None, expert_bio=None, hourly_rate=None,
                                 active_retainer="true")
        client = FakeHubspot(
            [payload([expert_record(1), expert_record(2)])],
            retainer_pages=[payload([retainer])],
        )

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["read"], 3)
        self.assertEqual(summary["stored"], 3)
        self.assertEqual(summary["new"], 3)
        self.assertEqual(summary["retainers"], 1)
        rows = self.rows()
        self.assertIs(rows[3]["active_retainer"], True)
        self.assertEqual(rows[3]["signs"], ["retainer"])
        self.assertIs(rows[1]["active_retainer"], False)

    def test_contact_found_by_both_searches_is_stored_once(self):
        both = expert_record(2, active_retainer="true")
        client = FakeHubspot(
            [payload([expert_record(1), both])],
            retainer_pages=[payload([both])],
        )

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["read"], 2)
        self.assertEqual(summary["stored"], 2)
        self.assertEqual(summary["new"], 2)
        self.assertEqual(summary["retainers"], 1)
        self.assertEqual(self.count("hubspot_experts"), 2)
        self.assertEqual(self.rows()[2]["signs"], ["expert_type", "bio", "hourly_rate", "retainer"])

    def test_retainer_search_pages_through(self):
        client = FakeHubspot(
            [payload([expert_record(1)])],
            retainer_pages=[
                payload([expert_record(4, active_retainer="true")], total=2, after="4"),
                payload([expert_record(5, active_retainer="true")], total=2),
            ],
        )

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(client.retainer_after, [None, "4"])
        self.assertEqual(summary["read"], 3)
        self.assertEqual(summary["retainers"], 2)

    def test_short_retainer_read_writes_nothing(self):
        client = FakeHubspot(
            [payload([expert_record(1)])],
            retainer_pages=[payload([expert_record(4, active_retainer="true")], total=3)],
        )

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: retainers: read 1 of 3")
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_too_many_retainers_stops_before_writing(self):
        client = FakeHubspot(
            [payload([expert_record(1)])],
            retainer_pages=[payload([expert_record(4, active_retainer="true")], total=9500,
                                    after="4")],
        )

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertEqual(error, "hubspot: retainers: 9500 matches, more than the search can page through")
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_retainer_mark_removed_is_stored_false(self):
        copy_experts(self.pool, FakeHubspot(
            [payload([expert_record(1, active_retainer="true")])],
            retainer_pages=[payload([expert_record(1, active_retainer="true")])],
        ))
        self.assertIs(self.rows()[1]["active_retainer"], True)

        summary, error = copy_experts(self.pool, FakeHubspot(
            [payload([expert_record(1, active_retainer="false")])]))

        self.assertIsNone(error)
        self.assertEqual(summary["retainers"], 0)
        row = self.rows()[1]
        self.assertIs(row["active_retainer"], False)
        self.assertNotIn("retainer", row["signs"])
        self.assertIsNone(row["gone_at"])

    def test_retainer_only_contact_whose_mark_is_removed_is_marked_gone(self):
        retainer = expert_record(3, attorney_type=None, expert_bio=None, hourly_rate=None,
                                 active_retainer="true")
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1)])],
                                            retainer_pages=[payload([retainer])]))

        summary, error = copy_experts(self.pool, FakeHubspot([payload([expert_record(1)])]))

        self.assertIsNone(error)
        self.assertEqual(summary["gone"], 1)
        self.assertIsNotNone(self.rows()[3]["gone_at"])

    def test_second_copy_updates_every_field_and_keeps_first_seen(self):
        first = expert_record(
            1,
            firstname="Ada",
            lastname="One",
            email="one@example.com",
            phone="111",
            company="Old Co",
            jobtitle="Old Title",
            lifecyclestage="lead",
            attorney_type="corporate",
            expert_specialty="Old Specialty",
            expert_bio="Old bio",
            cv="Old CV",
            cleaned_cv="Old clean CV",
            fee_schedule="Old fee schedule",
            litigation_history="Old history",
            hourly_rate="100",
            referral_fee="10",
            active_retainer="false",
        )
        copy_experts(self.pool, FakeHubspot([payload([first])]))
        before = self.rows()[1]

        second = expert_record(
            1,
            created_at="2026-02-01T04:05:06Z",
            updated_at="2026-02-02T04:05:06Z",
            firstname="Grace",
            lastname="Two",
            email="  TWO@Example.COM ",
            phone="222",
            company="New Co",
            jobtitle="New Title",
            lifecyclestage="customer",
            attorney_type="litigation",
            expert_specialty="New Specialty",
            expert_bio="New bio",
            cv="New CV",
            cleaned_cv="New clean CV",
            fee_schedule="New fee schedule",
            litigation_history="New history",
            hourly_rate="500",
            referral_fee="20",
            active_retainer="true",
        )
        summary, error = copy_experts(self.pool, FakeHubspot([payload([second])],
                                                             retainer_pages=[payload([second])]))

        self.assertIsNone(error)
        self.assertEqual(summary["new"], 0)
        self.assertEqual(summary["updated"], 1)
        after = self.rows()[1]
        expected = {
            "first_name": "Grace",
            "last_name": "Two",
            "email": "two@example.com",
            "phone": "222",
            "company": "New Co",
            "job_title": "New Title",
            "lifecycle_stage": "customer",
            "contact_type": "litigation",
            "expert_specialty": "New Specialty",
            "expert_bio": "New bio",
            "cv": "New CV",
            "cleaned_cv": "New clean CV",
            "fee_schedule": "New fee schedule",
            "litigation_history": "New history",
            "hourly_rate": Decimal(500),
            "referral_fee": Decimal(20),
            "signs": ["bio", "cv", "hourly_rate", "referral_fee", "retainer"],
            "active_retainer": True,
            "hs_created_at": datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC),
            "hs_updated_at": datetime(2026, 2, 2, 4, 5, 6, tzinfo=UTC),
        }
        for column, value in expected.items():
            with self.subTest(column=column):
                self.assertEqual(after[column], value)
        self.assertEqual(after["first_seen_at"], before["first_seen_at"])
        self.assertEqual(after["properties"]["firstname"], "Grace")

    def test_contact_no_longer_selected_is_marked_gone_not_deleted(self):
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1), expert_record(2)])]))

        summary, error = copy_experts(self.pool, FakeHubspot([payload([expert_record(1)], total=1)]))

        self.assertIsNone(error)
        self.assertEqual(summary["gone"], 1)
        self.assertEqual(self.count("hubspot_experts"), 2)
        rows = self.rows()
        self.assertIsNone(rows[1]["gone_at"])
        self.assertIsNotNone(rows[2]["gone_at"])

    def test_contact_back_again_is_no_longer_gone(self):
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1), expert_record(2)])]))
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1)], total=1)]))
        self.assertIsNotNone(self.rows()[2]["gone_at"])

        summary, error = copy_experts(
            self.pool, FakeHubspot([payload([expert_record(1), expert_record(2)])]))

        self.assertIsNone(error)
        self.assertIsNone(self.rows()[2]["gone_at"])
        self.assertEqual(summary["new"], 0)
        self.assertEqual(summary["updated"], 2)
        self.assertEqual(summary["gone"], 0)

    def test_gone_rows_keep_their_first_gone_time(self):
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1), expert_record(2)])]))
        copy_experts(self.pool, FakeHubspot([payload([expert_record(1)], total=1)]))
        first_gone = self.rows()[2]["gone_at"]

        summary, error = copy_experts(self.pool, FakeHubspot([payload([expert_record(1)], total=1)]))

        self.assertIsNone(error)
        self.assertEqual(summary["gone"], 0)
        self.assertEqual(self.rows()[2]["gone_at"], first_gone)

    def test_unreadable_record_is_skipped_and_counted(self):
        client = FakeHubspot([
            payload([expert_record(1), unreadable_record(2)], total=2),
        ])

        with self.assertLogs(level="WARNING") as captured:
            summary, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["read"], 2)
        self.assertEqual(summary["stored"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(self.count("hubspot_experts"), 1)
        text = "\n".join(captured.output)
        self.assertIn("parse: contact has no properties", text)

    def test_unreadable_record_keeps_its_row_and_is_not_gone(self):
        first = expert_record(
            1,
            firstname="Ada",
            email="ada@example.com",
            expert_bio="old bio",
            hourly_rate="350",
        )
        copy_experts(self.pool, FakeHubspot([payload([first])]))
        before = self.rows()[1]

        with self.assertLogs(level="WARNING"):
            summary, error = copy_experts(
                self.pool, FakeHubspot([payload([unreadable_record(1)], total=1)]))

        self.assertIsNone(error)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["stored"], 0)
        self.assertEqual(summary["gone"], 0)
        after = self.rows()[1]
        self.assertIsNone(after["gone_at"])
        self.assertEqual(after["first_name"], "Ada")
        self.assertEqual(after["expert_bio"], "old bio")
        self.assertEqual(after["hourly_rate"], Decimal(350))
        self.assertEqual(after["copied_at"], before["copied_at"])
        self.assertEqual(after["first_seen_at"], before["first_seen_at"])

    def test_more_than_ten_unreadable_stops(self):
        records = [unreadable_record(contact_id) for contact_id in range(1, 12)]
        client = FakeHubspot([payload(records, total=11)])

        summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertIn("11", error)
        self.assertEqual(self.count("hubspot_experts"), 0)

    def test_database_error_holds_no_values(self):
        secret = "leaked.person@example.com"
        data = expert_record(1)
        data["createdAt"] = secret
        row, error = expert_row(data)
        self.assertIsNone(error)
        row["hs_created_at"] = secret

        _, db_error = save_experts(self.pool, [row], [1])

        self.assertTrue(db_error.startswith("db: save experts: "))
        self.assertNotIn(secret, db_error)

        bad = expert_record(1)
        bad["createdAt"] = secret
        client = FakeHubspot([payload([bad])])
        with self.assertLogs(level="DEBUG") as captured:
            summary, error = copy_experts(self.pool, client)

        self.assertIsNone(summary)
        self.assertNotIn(secret, error)
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_logs_hold_no_names_emails_or_fees(self):
        record = expert_record(
            1,
            firstname="Hidden Name",
            lastname="Hidden Last",
            email="hidden.person@example.com",
            expert_bio="hidden bio",
            cv="hidden cv",
            fee_schedule="hidden fee",
            hourly_rate="987",
        )
        client = FakeHubspot([payload([record])])

        with self.assertLogs(level="DEBUG") as captured:
            _, error = copy_experts(self.pool, client)

        self.assertIsNone(error)
        text = "\n".join(captured.output)
        for value in ("Hidden Name", "Hidden Last", "hidden.person@example.com",
                      "hidden bio", "hidden cv", "hidden fee", "987"):
            with self.subTest(value=value):
                self.assertNotIn(value, text)

    def test_grafana_reader_cannot_read_the_table(self):
        self.drop_role()
        created, error = ensure_reader(self.pool, TEST_ROLE, TEST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)
        reader_url = url_for_role(TEST_DATABASE_URL, TEST_ROLE, TEST_PASSWORD)

        with psycopg.connect(reader_url) as conn:
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT * FROM hubspot_experts").fetchall()
            conn.rollback()

    def test_email_and_contact_type_are_indexed(self):
        with self.pool.connection() as conn:
            definitions = [
                row[1] for row in conn.execute(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'hubspot_experts'"
                ).fetchall()
            ]

        self.assertTrue(any("(email)" in definition for definition in definitions), definitions)
        self.assertTrue(any("(contact_type)" in definition for definition in definitions), definitions)

    def test_schema_can_be_applied_twice_and_keeps_rows(self):
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO hubspot_experts (contact_id, first_name) VALUES (1, 'kept')")

        first, error = apply_schema(self.pool)
        self.assertIsNone(error)
        second, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(self.count("hubspot_experts"), 1)
        self.assertIs(self.rows()[1]["active_retainer"], False)

    def drop_role(self):
        with self.pool.connection() as conn:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (TEST_ROLE,)).fetchone()
            if exists is None:
                return
            conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(TEST_ROLE)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(TEST_ROLE)))

    def tearDown(self):
        self.drop_role()


if __name__ == "__main__":
    unittest.main()
