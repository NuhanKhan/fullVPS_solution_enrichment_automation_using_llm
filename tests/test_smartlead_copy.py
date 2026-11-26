import csv
import io
import json
import os
import unittest
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import InsufficientPrivilege
from psycopg_pool import ConnectionPool

from enrichment import smartlead_copy
from enrichment.config import SMARTLEAD_EXPORT_TIMEOUT, SMARTLEAD_PAGE_TIMEOUT
from enrichment.db import apply_schema
from enrichment.grafana_reader import ensure_reader
from enrichment.smartlead_copy import copy_all
from enrichment.smartlead_parse import leads_from_csv

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = (
    "DROP TABLE IF EXISTS spending_reservations, spending_limits, smartlead_emails, smartlead_leads, smartlead_progress, "
    "smartlead_campaigns, smartlead_categories, job_steps, jobs, runs, ocr_texts, extracts CASCADE"
)

LEAD_COLUMNS = [
    "id", "campaign_lead_map_id", "status", "category", "is_interested", "created_at",
    "first_name", "last_name", "email", "phone_number", "company_name", "website",
    "location", "custom_fields", "linkedin_profile", "company_url", "is_unsubscribed",
    "unsubscribed_client_id_map", "last_email_sequence_sent", "open_count", "click_count",
    "reply_count",
]

TEST_ROLE = "grafana_reader_smartlead_test"
TEST_PASSWORD = "smartlead-reader-password"

BAD_LEADS_PATH = "/campaigns/1/leads-export"


class FakeResponse:

    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code
        self.url = "https://server.smartlead.ai/api/v1/"


class FakeSmartlead:
    """A Smartlead API that only serves the four allowed GET paths from memory."""

    def __init__(self, campaigns: list[dict], leads: dict[int, str],
                 emails: dict[int, list[dict]] | None = None,
                 categories: list[dict] | None = None):
        self.campaigns = campaigns
        self.leads = leads
        self.emails = emails or {}
        self.categories = categories or []
        self.errors = {}
        self.page_handlers = {}
        self.requests = []
        self.timeouts = []

    def get(self, path: str, params: dict | None = None, timeout: int | None = None):
        self.requests.append((path, dict(params or {})))
        self.timeouts.append((path, timeout))
        if path in self.errors:
            return None, self.errors[path]
        if path == "/campaigns/":
            return FakeResponse(json.dumps(self.campaigns)), None
        if path == "/leads/fetch-categories":
            return FakeResponse(json.dumps(self.categories)), None
        if path.endswith("/leads-export"):
            return FakeResponse(self.leads[self.campaign_id(path)]), None
        if path.endswith("/statistics"):
            campaign_id = self.campaign_id(path)
            offset = int((params or {}).get("offset", 0))
            handler = self.page_handlers.get(campaign_id)
            if handler is not None:
                payload = handler(offset)
            else:
                payload = self.page(campaign_id, offset)
            return FakeResponse(json.dumps(payload)), None
        raise AssertionError(f"unexpected path {path}")

    def page(self, campaign_id: int, offset: int) -> dict:
        emails = self.emails.get(campaign_id, [])
        return {
            "total_stats": str(len(emails)),
            "data": emails[offset:offset + 1000],
            "offset": offset,
            "limit": 1000,
        }

    @staticmethod
    def campaign_id(path: str) -> int:
        return int(path.split("/")[2])

    def statistics_offsets(self, campaign_id: int | None = None) -> list[int]:
        offsets = []
        for path, params in self.requests:
            if not path.endswith("/statistics"):
                continue
            if campaign_id is None or self.campaign_id(path) == campaign_id:
                offsets.append(int(params["offset"]))
        return offsets

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]


def campaign(campaign_id: int, name: str = "") -> dict:
    return {
        "id": campaign_id,
        "name": name,
        "status": "ACTIVE",
        "client_id": None,
        "parent_campaign_id": None,
        "created_at": "2026-01-02T03:04:05Z",
        "track_settings": [],
    }


def lead_record(map_id: int, email: str, lead_id: int | None = None, **overrides) -> dict:
    record = {
        "id": str(lead_id or map_id),
        "campaign_lead_map_id": str(map_id),
        "status": "ACTIVE",
        "category": "interested",
        "is_interested": "true",
        "created_at": "2026-01-02T03:04:05Z",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": email,
        "phone_number": "",
        "company_name": "",
        "website": "",
        "location": "",
        "custom_fields": "{}",
        "linkedin_profile": "",
        "company_url": "",
        "is_unsubscribed": "false",
        "unsubscribed_client_id_map": "",
        "last_email_sequence_sent": "1",
        "open_count": "0",
        "click_count": "0",
        "reply_count": "0",
    }
    record.update(overrides)
    return record


def leads_csv(records: list[dict]) -> str:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=LEAD_COLUMNS)
    writer.writeheader()
    writer.writerows(records)
    return output.getvalue()


def email_record(stats_id: str, lead_email: str, **overrides) -> dict:
    record = {
        "lead_name": "Ada Lovelace",
        "lead_email": lead_email,
        "lead_category": "interested",
        "sequence_number": "1",
        "stats_id": stats_id,
        "email_campaign_seq_id": f"seq-{stats_id}",
        "seq_variant_id": "1",
        "email_subject": "Hello",
        "email_message": "<p>Hi</p>",
        "sent_time": "2026-01-02T03:04:05Z",
        "open_time": "",
        "click_time": "",
        "reply_time": "",
        "open_count": "0",
        "click_count": "0",
        "is_unsubscribed": "false",
        "is_bounced": "false",
        "sender_bounce": "false",
        "ignore_reply": "false",
    }
    record.update(overrides)
    return record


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

    def progress(self, campaign_id: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT leads_copied, leads_done_at, emails_offset, emails_total, emails_stored, "
                "emails_done_at, error FROM smartlead_progress WHERE campaign_id = %s",
                (campaign_id,),
            ).fetchone()
        keys = ("leads_copied", "leads_done_at", "emails_offset", "emails_total",
                "emails_stored", "emails_done_at", "error")
        return dict(zip(keys, row))

    def test_copies_campaigns_leads_and_emails(self):
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com"), lead_record(12, "bob@example.com")])},
            {1: [email_record("s1", "ada@example.com"), email_record("s2", "bob@example.com")]},
            [{"id": 3, "name": "Interested", "sentiment_type": "positive"}],
        )

        summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(self.count("smartlead_campaigns"), 1)
        self.assertEqual(self.count("smartlead_categories"), 1)
        self.assertEqual(self.count("smartlead_leads"), 2)
        self.assertEqual(self.count("smartlead_emails"), 2)
        progress = self.progress(1)
        self.assertEqual(progress["leads_copied"], 2)
        self.assertIsNotNone(progress["leads_done_at"])
        self.assertEqual(progress["emails_total"], 2)
        self.assertEqual(progress["emails_stored"], 2)
        self.assertIsNotNone(progress["emails_done_at"])
        self.assertIsNone(progress["error"])
        self.assertEqual(summary["leads"], 2)
        self.assertEqual(summary["emails"], 2)

    def test_two_pages_and_a_short_last_page(self):
        emails = [email_record(f"s{index}", f"person{index}@example.com") for index in range(1001)]
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: emails})

        summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(self.count("smartlead_emails"), 1001)
        self.assertEqual(client.statistics_offsets(1), [0, 1000])
        self.assertEqual(summary["emails"], 1001)

    def test_exactly_1000_emails_reads_one_empty_page(self):
        emails = [email_record(f"s{index}", f"person{index}@example.com") for index in range(1000)]
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: emails})

        _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(self.count("smartlead_emails"), 1000)
        self.assertEqual(client.statistics_offsets(1), [0, 1000])

    def test_crash_between_pages_continues_with_the_next_page(self):
        emails = [email_record(f"s{index}", f"person{index}@example.com") for index in range(1500)]
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: emails})
        original_count = smartlead_copy.count_emails
        calls = {"count": 0}

        def flaky_count(conn, campaign_id):
            calls["count"] += 1
            if calls["count"] == 2:
                raise psycopg.Error("page two is broken")
            return original_count(conn, campaign_id)

        with patch("enrichment.smartlead_copy.count_emails", side_effect=flaky_count):
            _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(self.count("smartlead_emails"), 1000)
        progress = self.progress(1)
        self.assertEqual(progress["emails_offset"], 1000)
        self.assertEqual(progress["emails_stored"], 1000)
        self.assertIsNone(progress["emails_done_at"])
        self.assertIsNotNone(progress["error"])

        second = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: emails})
        _, error = copy_all(self.pool, second)

        self.assertIsNone(error)
        self.assertEqual(second.statistics_offsets(1), [1000])
        self.assertEqual(self.count("smartlead_emails"), 1500)
        progress = self.progress(1)
        self.assertIsNotNone(progress["emails_done_at"])
        self.assertEqual(progress["emails_stored"], 1500)
        self.assertIsNone(progress["error"])

    def test_second_run_makes_no_email_requests_for_finished_campaigns(self):
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com")])},
            {1: [email_record("s1", "ada@example.com")]},
        )
        copy_all(self.pool, client)

        second = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com")])},
            {1: [email_record("s1", "ada@example.com")]},
        )
        summary, error = copy_all(self.pool, second)

        self.assertIsNone(error)
        self.assertEqual([path for path in second.paths() if "/campaigns/1/" in path], [])
        self.assertEqual(self.count("smartlead_emails"), 1)
        self.assertEqual(summary["skipped"], 1)

    def test_refresh_reads_again_and_adds_nothing_twice(self):
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com")])},
            {1: [email_record("s1", "ada@example.com")]},
        )
        copy_all(self.pool, client)

        second = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com")])},
            {1: [email_record("s1", "ada@example.com")]},
        )
        _, error = copy_all(self.pool, second, refresh=True)

        self.assertIsNone(error)
        self.assertEqual(second.statistics_offsets(1), [0])
        self.assertIn("/campaigns/1/leads-export", second.paths())
        self.assertEqual(self.count("smartlead_emails"), 1)
        self.assertEqual(self.count("smartlead_leads"), 1)

    def test_refresh_updates_reply_bounce_and_category(self):
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([lead_record(11, "ada@example.com")])},
            {1: [email_record("s1", "ada@example.com", lead_category="old")]},
        )
        copy_all(self.pool, client)

        client.emails[1] = [email_record(
            "s1", "ada@example.com", lead_category="new",
            reply_time="2026-02-03T04:05:06Z", is_bounced="true",
        )]
        _, error = copy_all(self.pool, client, refresh=True)

        self.assertIsNone(error)
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT lead_category, reply_time, is_bounced FROM smartlead_emails "
                "WHERE stats_id = 's1'"
            ).fetchone()
        self.assertEqual(row[0], "new")
        self.assertIsNotNone(row[1])
        self.assertTrue(row[2])

    def test_database_error_holds_no_values(self):
        secret = "leaked.person@example.com"
        record = lead_record(11, "ada@example.com", created_at=secret)
        rows, error = leads_from_csv(leads_csv([record]))
        self.assertIsNone(error)

        _, db_error = smartlead_copy.save_leads(self.pool, 1, rows)

        self.assertTrue(db_error.startswith("db: save leads: "))
        self.assertNotIn(secret, db_error)

        client = FakeSmartlead([campaign(1)], {1: leads_csv([record])})
        with self.assertLogs(level="WARNING") as captured:
            summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        stored_error = self.progress(1)["error"]
        text = "\n".join(captured.output)
        for message in (db_error, stored_error, text):
            self.assertNotIn(secret, message)
        self.assertIn("campaign 1 failed", text)
        self.assertIn(stored_error, text)

    def test_nul_row_is_stored(self):
        record = lead_record(
            11, "ada\x00@example.com", first_name="Ada\x00",
            custom_fields=json.dumps({"a\x00b": ["c\x00d"]}),
        )
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([record])},
            {1: [email_record("s1", "ada\x00@example.com", email_message="<p>Hi\x00</p>")]},
        )

        _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        with self.pool.connection() as conn:
            lead = conn.execute(
                "SELECT email, first_name, custom_fields FROM smartlead_leads WHERE map_id = 11"
            ).fetchone()
            email = conn.execute(
                "SELECT lead_email, body FROM smartlead_emails WHERE stats_id = 's1'"
            ).fetchone()
        for value in (lead[0], lead[1], lead[2], email[0], email[1]):
            self.assertNotIn("\x00", str(value))
        self.assertEqual(lead[0], "ada@example.com")
        self.assertEqual(lead[2], {"ab": ["cd"]})
        self.assertEqual(email[1], "<p>Hi</p>")

    def test_cut_emoji_is_stored(self):
        # Half of an emoji: JSON can carry it, UTF-8 and jsonb cannot
        record = lead_record(11, "ada@example.com", first_name="Ada",
                             custom_fields='{"note": "hi \\ud83d"}')
        client = FakeSmartlead(
            [campaign(1)],
            {1: leads_csv([record])},
            {1: [email_record("s1", "ada@example.com", email_message="<p>Hi \ud83d</p>")]},
        )

        _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        with self.pool.connection() as conn:
            fields = conn.execute("SELECT custom_fields FROM smartlead_leads WHERE map_id = 11").fetchone()[0]
            body = conn.execute("SELECT body FROM smartlead_emails WHERE stats_id = 's1'").fetchone()[0]
        self.assertEqual(fields, {"note": "hi ?"})
        self.assertEqual(body, "<p>Hi ?</p>")

    def test_unknown_campaign_id_is_an_error(self):
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])})

        summary, error = copy_all(self.pool, client, campaign_ids=[5])

        self.assertIsNone(summary)
        self.assertEqual(error, "smartlead: campaign 5 not found")
        self.assertEqual(client.paths(), ["/campaigns/"])
        self.assertEqual(self.count("smartlead_campaigns"), 0)

    def test_unreadable_campaign_record_is_counted_as_failed(self):
        client = FakeSmartlead([campaign(1), {"id": 2}], {1: leads_csv([])})

        summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["campaigns"], 1)
        self.assertEqual(summary["failed"], 1)

    def test_export_uses_its_own_timeout(self):
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: []})

        copy_all(self.pool, client)

        timeouts = dict(client.timeouts)
        self.assertEqual(timeouts["/campaigns/1/leads-export"], SMARTLEAD_EXPORT_TIMEOUT)
        self.assertEqual(timeouts["/campaigns/1/statistics"], SMARTLEAD_PAGE_TIMEOUT)
        self.assertNotEqual(SMARTLEAD_EXPORT_TIMEOUT, SMARTLEAD_PAGE_TIMEOUT)

    def test_list_that_moved_is_read_once_more(self):
        first_read = [
            email_record("s0", "person0@example.com", lead_category="old"),
            email_record("s1", "person1@example.com"),
        ]
        second_read = [
            email_record("s0", "person0@example.com", lead_category="new",
                         reply_time="2026-02-03T04:05:06Z", is_bounced="true"),
            email_record("s1", "person1@example.com"),
            email_record("s2", "person2@example.com"),
        ]
        client = FakeSmartlead([campaign(1)], {1: leads_csv([])}, {1: first_read})
        calls = []

        def handler(offset):
            calls.append(offset)
            data = first_read if len(calls) == 1 else second_read
            return {"total_stats": "3", "data": data, "offset": offset, "limit": 1000}

        client.page_handlers[1] = handler

        _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(calls, [0, 0])
        self.assertEqual(self.count("smartlead_emails"), 3)
        self.assertIsNone(self.progress(1)["error"])
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT lead_category, reply_time, is_bounced FROM smartlead_emails "
                "WHERE stats_id = 's0'"
            ).fetchone()
        self.assertEqual(row[0], "new")
        self.assertIsNotNone(row[1])
        self.assertTrue(row[2])

    def test_still_short_is_recorded_and_the_copy_goes_on(self):
        short = [email_record(f"s{index}", f"person{index}@example.com") for index in range(2)]
        second_campaign = [email_record("other", "other@example.com")]
        client = FakeSmartlead(
            [campaign(1), campaign(2)],
            {1: leads_csv([]), 2: leads_csv([])},
            {1: short, 2: second_campaign},
        )
        client.page_handlers[1] = lambda offset: {
            "total_stats": "3", "data": short, "offset": offset, "limit": 1000,
        }

        with self.assertLogs(level="WARNING") as captured:
            _, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        progress = self.progress(1)
        self.assertEqual(progress["error"], "stored 2 of 3")
        self.assertIsNone(progress["emails_done_at"])
        self.assertEqual(progress["emails_offset"], 0)
        self.assertEqual(client.statistics_offsets(1), [0, 0])
        self.assertEqual(self.count("smartlead_emails"), 3)
        self.assertIsNotNone(self.progress(2)["emails_done_at"])
        text = "\n".join(captured.output)
        self.assertIn("campaign 1", text)
        self.assertIn("stored 2 of 3", text)

    def test_lead_removed_from_the_export_is_removed_but_its_emails_stay(self):
        client = FakeSmartlead(
            [campaign(1), campaign(2)],
            {
                1: leads_csv([lead_record(11, "ada@example.com"), lead_record(12, "bob@example.com")]),
                2: leads_csv([lead_record(21, "cara@example.com")]),
            },
            {
                1: [email_record("s1", "ada@example.com"), email_record("s2", "bob@example.com")],
                2: [email_record("s3", "cara@example.com")],
            },
        )
        copy_all(self.pool, client)

        client.leads[1] = leads_csv([lead_record(11, "ada@example.com")])
        _, error = copy_all(self.pool, client, campaign_ids=[1], refresh=True)

        self.assertIsNone(error)
        self.assertEqual(self.count("smartlead_leads"), 2)
        self.assertEqual(self.count("smartlead_emails"), 3)
        with self.pool.connection() as conn:
            leads = conn.execute("SELECT email FROM smartlead_leads ORDER BY email").fetchall()
            emails = conn.execute("SELECT lead_email FROM smartlead_emails ORDER BY lead_email").fetchall()
        self.assertEqual([row[0] for row in leads], ["ada@example.com", "cara@example.com"])
        self.assertEqual([row[0] for row in emails],
                         ["ada@example.com", "bob@example.com", "cara@example.com"])

    def test_one_failed_campaign_does_not_stop_the_others(self):
        client = FakeSmartlead(
            [campaign(1), campaign(2)],
            {1: leads_csv([]), 2: leads_csv([lead_record(21, "second@example.com")])},
            {2: [email_record("s2", "second@example.com")]},
        )
        client.errors[BAD_LEADS_PATH] = "smartlead: HTTP 500"

        summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 1)
        self.assertIsNotNone(self.progress(1)["error"])
        self.assertIsNotNone(self.progress(2)["emails_done_at"])
        self.assertEqual(self.count("smartlead_emails"), 1)

    def test_three_failures_in_a_row_stop(self):
        client = FakeSmartlead(
            [campaign(1), campaign(2), campaign(3), campaign(4)],
            {campaign_id: leads_csv([]) for campaign_id in (1, 2, 3, 4)},
        )
        for campaign_id in (1, 2, 3, 4):
            client.errors[f"/campaigns/{campaign_id}/leads-export"] = "smartlead: HTTP 500"

        summary, error = copy_all(self.pool, client)

        self.assertIsNotNone(error)
        self.assertTrue(error.startswith("copy: "))
        self.assertEqual(summary["failed"], 3)
        self.assertNotIn("/campaigns/4/leads-export", client.paths())
        self.assertIsNotNone(self.progress(1)["error"])
        self.assertIsNotNone(self.progress(2)["error"])
        self.assertIsNotNone(self.progress(3)["error"])

    def test_failures_that_are_not_in_a_row_do_not_stop_the_copy(self):
        ids = (1, 2, 3, 4, 5)
        client = FakeSmartlead([campaign(i) for i in ids], {i: leads_csv([]) for i in ids})
        for campaign_id in (1, 2, 4, 5):
            client.errors[f"/campaigns/{campaign_id}/leads-export"] = "smartlead: HTTP 500"

        summary, error = copy_all(self.pool, client)

        self.assertIsNone(error)
        self.assertEqual(summary["failed"], 4)
        self.assertEqual(summary["campaigns"], 1)

    def test_only_the_named_campaign_is_copied(self):
        client = FakeSmartlead(
            [campaign(1), campaign(2)],
            {1: leads_csv([lead_record(11, "ada@example.com")]), 2: leads_csv([lead_record(21, "bob@example.com")])},
        )

        _, error = copy_all(self.pool, client, campaign_ids=[2])

        self.assertIsNone(error)
        self.assertNotIn("/campaigns/1/leads-export", client.paths())
        self.assertEqual(self.count("smartlead_leads"), 1)

    def test_leads_are_replaced_in_one_transaction(self):
        client = FakeSmartlead([campaign(1)], {1: leads_csv([lead_record(11, "ada@example.com")])})
        copy_all(self.pool, client)
        client.leads[1] = leads_csv([lead_record(12, "bob@example.com")])

        with patch("enrichment.smartlead_copy.LEAD_DELETE_SQL", "SELECT broken FROM nowhere WHERE %s = ANY(%s)"):
            copy_all(self.pool, client, refresh=True)

        with self.pool.connection() as conn:
            leads = conn.execute("SELECT email FROM smartlead_leads").fetchall()
        self.assertEqual([row[0] for row in leads], ["ada@example.com"])

    def test_logs_hold_no_names_or_emails(self):
        campaign_name = "Secret Campaign Name"
        email_address = "hidden.person@example.com"
        subject = "Hidden Subject Line"
        client = FakeSmartlead(
            [campaign(1, campaign_name)],
            {1: leads_csv([lead_record(11, email_address)])},
            {1: [email_record("s1", email_address, email_subject=subject)]},
        )

        with self.assertLogs(level="DEBUG") as captured:
            copy_all(self.pool, client)

        text = "\n".join(captured.output)
        self.assertNotIn(campaign_name, text)
        self.assertNotIn(email_address, text)
        self.assertNotIn(subject, text)

    def test_grafana_reader_cannot_read_the_tables(self):
        self.drop_role()
        created, error = ensure_reader(self.pool, TEST_ROLE, TEST_PASSWORD)
        self.assertIsNone(error)
        self.assertTrue(created)
        reader_url = url_for_role(TEST_DATABASE_URL, TEST_ROLE, TEST_PASSWORD)

        with psycopg.connect(reader_url) as conn:
            for table in ("smartlead_campaigns", "smartlead_categories", "smartlead_leads",
                          "smartlead_emails", "smartlead_progress"):
                with self.assertRaises(InsufficientPrivilege, msg=f"{table} must not be readable"):
                    conn.execute(f"SELECT * FROM {table}").fetchall()
                conn.rollback()

    def test_schema_can_be_applied_twice_and_keeps_rows(self):
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO smartlead_campaigns (id, name) VALUES (1, 'kept')")

        first, error = apply_schema(self.pool)
        self.assertIsNone(error)
        second, error = apply_schema(self.pool)

        self.assertIsNone(error)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertEqual(self.count("smartlead_campaigns"), 1)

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
