import csv
import io
import json
import unittest

from enrichment.smartlead_parse import (
    campaign_row,
    category_row,
    email_page,
    email_row,
    leads_from_csv,
)

LEAD_COLUMNS = [
    "id", "campaign_lead_map_id", "status", "category", "is_interested", "created_at",
    "first_name", "last_name", "email", "phone_number", "company_name", "website",
    "location", "custom_fields", "linkedin_profile", "company_url", "is_unsubscribed",
    "unsubscribed_client_id_map", "last_email_sequence_sent", "open_count", "click_count",
    "reply_count",
]

LEAD = {
    "id": "501",
    "campaign_lead_map_id": "9001",
    "status": "ACTIVE",
    "category": "interested",
    "is_interested": "true",
    "created_at": "2026-01-02T03:04:05Z",
    "first_name": "Ada",
    "last_name": "Lovelace",
    "email": "ada@example.com",
    "phone_number": "+1 555 0100",
    "company_name": "Acme, Inc.",
    "website": "https://example.com",
    "location": "London",
    "custom_fields": '{"industry": "tech"}',
    "linkedin_profile": "https://linkedin.example/ada",
    "company_url": "https://example.com",
    "is_unsubscribed": "false",
    "unsubscribed_client_id_map": "",
    "last_email_sequence_sent": "3",
    "open_count": "2",
    "click_count": "0",
    "reply_count": "1",
}

EMAIL = {
    "lead_name": "Ada Lovelace",
    "lead_email": "ada@example.com",
    "lead_category": "interested",
    "sequence_number": "1",
    "stats_id": "stats-1",
    "email_campaign_seq_id": "seq-1",
    "seq_variant_id": "2",
    "email_subject": "Hello",
    "email_message": "<p>Hi</p>",
    "sent_time": "2026-01-02T03:04:05Z",
    "open_time": "2026-01-02T04:00:00Z",
    "click_time": "",
    "reply_time": "",
    "open_count": "1",
    "click_count": "0",
    "is_unsubscribed": "false",
    "is_bounced": "false",
    "sender_bounce": "false",
    "ignore_reply": "false",
}

CAMPAIGN = {
    "id": 7,
    "name": "",
    "status": "ACTIVE",
    "client_id": 12,
    "parent_campaign_id": None,
    "created_at": "2026-01-02T03:04:05Z",
    "track_settings": ["OPEN"],
}

CATEGORY = {"id": 3, "name": "Interested", "sentiment_type": "positive"}


def lead_csv(records: list[dict], columns: list[str] | None = None) -> str:
    columns = columns or LEAD_COLUMNS
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    writer.writerows([{key: value for key, value in record.items() if key in columns}
                      for record in records])
    return output.getvalue()


class TestLeadsFromCsv(unittest.TestCase):

    def test_leads_csv_with_commas_quotes_and_newlines(self):
        record = dict(LEAD, company_name='Acme, "The Works" Ltd', first_name="Grace\nHopper")

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company_name"], 'Acme, "The Works" Ltd')
        self.assertEqual(rows[0]["first_name"], "Grace\nHopper")
        self.assertEqual(rows[0]["custom_fields"], {"industry": "tech"})

    def test_email_is_trimmed_and_lower_case(self):
        rows, error = leads_from_csv(lead_csv([dict(LEAD, email="  Ada@Example.COM ")]))

        self.assertIsNone(error)
        self.assertEqual(rows[0]["email"], "ada@example.com")

    def test_blank_custom_fields(self):
        record = dict(LEAD, custom_fields="", unsubscribed_client_id_map="")

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(rows[0]["custom_fields"], {})
        self.assertEqual(rows[0]["unsubscribed_clients"], {})
        self.assertEqual(rows[0]["json_errors"], 0)

    def test_broken_custom_fields_are_counted(self):
        record = dict(LEAD, custom_fields="{not json", unsubscribed_client_id_map="[] trailing")

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(rows[0]["custom_fields"], {})
        self.assertEqual(rows[0]["unsubscribed_clients"], {})
        self.assertEqual(rows[0]["json_errors"], 2)

    def test_missing_column_is_named(self):
        columns = [column for column in LEAD_COLUMNS if column != "reply_count"]

        rows, error = leads_from_csv(lead_csv([LEAD], columns))

        self.assertIsNone(rows)
        self.assertIn("reply_count", error)

    def test_lead_without_map_id_is_named(self):
        record = dict(LEAD, campaign_lead_map_id="")

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(rows)
        self.assertIn("campaign_lead_map_id", error)
        self.assertTrue(error.startswith("parse: "))

    def test_unreadable_csv_is_an_error(self):
        text = lead_csv([LEAD]).replace("Ada", "A\rda")

        rows, error = leads_from_csv(text)

        self.assertIsNone(rows)
        self.assertEqual(error, "parse: leads export is not readable")

    def test_very_long_field_is_read(self):
        long_name = "A" * 200_000
        record = dict(LEAD, company_name=long_name)

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(len(rows[0]["company_name"]), len(long_name))

    def test_nul_is_removed_from_text_and_body(self):
        record = dict(LEAD, first_name="Ada\x00", company_name="Acme\x00 Inc")

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(rows[0]["first_name"], "Ada")
        self.assertEqual(rows[0]["company_name"], "Acme Inc")

        email, error = email_row(dict(EMAIL, email_message="<p>Hi\x00</p>", lead_name="Ada\x00"))

        self.assertIsNone(error)
        self.assertEqual(email["body"], "<p>Hi</p>")
        self.assertEqual(email["lead_name"], "Ada")

    def test_nul_is_removed_inside_custom_fields(self):
        payload = {"comp\x00any": {"nest\x00ed": "va\x00lue"}}
        record = dict(LEAD, custom_fields=json.dumps(payload))

        rows, error = leads_from_csv(lead_csv([record]))

        self.assertIsNone(error)
        self.assertEqual(rows[0]["custom_fields"], {"company": {"nested": "value"}})

    def test_missing_campaign_key_is_named(self):
        record = dict(CAMPAIGN)
        del record["track_settings"]

        row, error = campaign_row(record)

        self.assertIsNone(row)
        self.assertIn("track_settings", error)

    def test_campaign_row_keeps_track_settings(self):
        row, error = campaign_row(CAMPAIGN)

        self.assertIsNone(error)
        self.assertEqual(row["id"], 7)
        self.assertEqual(row["track_settings"], ["OPEN"])

    def test_category_row_maps_the_sentiment_column(self):
        row, error = category_row(CATEGORY)

        self.assertIsNone(error)
        self.assertEqual(row["id"], 3)
        self.assertEqual(row["name"], "Interested")
        self.assertEqual(row["sentiment"], "positive")


class TestEmailPage(unittest.TestCase):

    def test_total_stats_as_text(self):
        rows, total, error = email_page({"total_stats": "8401", "data": []})

        self.assertIsNone(error)
        self.assertEqual(rows, [])
        self.assertEqual(total, 8401)

    def test_empty_page(self):
        rows, total, error = email_page({"total_stats": "0", "data": [], "offset": 0, "limit": 1000})

        self.assertIsNone(error)
        self.assertEqual(rows, [])
        self.assertEqual(total, 0)

    def test_total_stats_that_is_no_number_is_an_error_that_names_it(self):
        rows, total, error = email_page({"total_stats": "many", "data": []})

        self.assertIsNone(rows)
        self.assertIsNone(total)
        self.assertIn("total_stats", error)

    def test_missing_page_key_is_named(self):
        rows, total, error = email_page({"total_stats": "1"})

        self.assertIsNone(rows)
        self.assertIsNone(total)
        self.assertIn("data", error)

    def test_null_times_stay_null(self):
        record = dict(EMAIL, open_time="", click_time=None, reply_time="")

        rows, total, error = email_page({"total_stats": "1", "data": [record]})

        self.assertIsNone(error)
        self.assertEqual(total, 1)
        self.assertIsNone(rows[0]["open_time"])
        self.assertIsNone(rows[0]["click_time"])
        self.assertIsNone(rows[0]["reply_time"])

    def test_reply_time_is_stored_as_it_is(self):
        record = dict(EMAIL, reply_time="2026-02-03T04:05:06Z", sender_bounce="true")

        rows, _, error = email_page({"total_stats": "1", "data": [record]})

        self.assertIsNone(error)
        self.assertEqual(rows[0]["reply_time"], "2026-02-03T04:05:06Z")
        self.assertTrue(rows[0]["sender_bounce"])

    def test_email_is_trimmed_and_lower_case(self):
        row, error = email_row(dict(EMAIL, lead_email="  X@Y.COM "))

        self.assertIsNone(error)
        self.assertEqual(row["lead_email"], "x@y.com")


if __name__ == "__main__":
    unittest.main()
