import unittest
from decimal import Decimal

from enrichment.config import HUBSPOT_EXPERT_PROPERTIES
from enrichment.hubspot_parse import (
    RETAINER_FILTERS,
    SEARCH_QUERIES,
    expert_row,
    expert_signs,
    missing_properties,
    page,
    search_body,
)

HUBSPOT_MAX_FILTER_GROUPS = 5


def record(contact_id: str | None = "123", **properties):
    values = {
        "hs_object_id": contact_id,
        "firstname": "Ada",
        "lastname": "Lovelace",
        "email": "ada@example.com",
        "attorney_type": None,
        "expert_bio": None,
        "cv": None,
        "hourly_rate": None,
        "referral_fee": None,
    }
    values.update(properties)
    data = {
        "properties": values,
        "createdAt": "2026-01-02T03:04:05Z",
        "updatedAt": "2026-01-03T04:05:06Z",
        "archived": False,
    }
    if contact_id is not None:
        data["id"] = contact_id
    return data


class TestSearchBody(unittest.TestCase):

    def test_search_body_has_the_five_groups_sorted_by_id(self):
        body = search_body()

        groups = body["filterGroups"]
        self.assertEqual(len(groups), 5)
        self.assertEqual(groups[0], {"filters": [
            {"propertyName": "attorney_type", "operator": "EQ", "value": "corporate"},
        ]})
        self.assertEqual(groups[1], {"filters": [
            {"propertyName": "expert_bio", "operator": "HAS_PROPERTY"},
        ]})
        self.assertEqual(groups[2], {"filters": [
            {"propertyName": "cv", "operator": "HAS_PROPERTY"},
        ]})
        self.assertEqual(groups[3], {"filters": [
            {"propertyName": "hourly_rate", "operator": "HAS_PROPERTY"},
        ]})
        self.assertEqual(groups[4], {"filters": [
            {"propertyName": "referral_fee", "operator": "HAS_PROPERTY"},
        ]})
        self.assertEqual(body["sorts"], [{"propertyName": "hs_object_id", "direction": "ASCENDING"}])
        self.assertEqual(body["limit"], 200)
        self.assertEqual(body["properties"], list(HUBSPOT_EXPERT_PROPERTIES))

    def test_search_body_never_asks_for_w9_or_documents(self):
        body = search_body()

        self.assertNotIn("w9", body["properties"])
        self.assertNotIn("documents", body["properties"])

    def test_after_only_when_given(self):
        self.assertNotIn("after", search_body())
        self.assertNotIn("after", search_body(None))
        self.assertEqual(search_body("200")["after"], "200")

    def test_retainer_search_asks_only_for_active_retainer_true(self):
        body = search_body("400", RETAINER_FILTERS)

        self.assertEqual(body["filterGroups"], [{"filters": [
            {"propertyName": "active_retainer", "operator": "EQ", "value": "true"},
        ]}])
        self.assertEqual(body["after"], "400")
        self.assertEqual(body["sorts"], [{"propertyName": "hs_object_id", "direction": "ASCENDING"}])
        self.assertEqual(body["limit"], 200)
        self.assertEqual(body["properties"], list(HUBSPOT_EXPERT_PROPERTIES))

    def test_two_searches_experts_first_then_retainers(self):
        self.assertEqual([name for name, _ in SEARCH_QUERIES], ["experts", "retainers"])
        self.assertEqual(search_body(None, SEARCH_QUERIES[0][1]), search_body())
        self.assertEqual(SEARCH_QUERIES[1][1], RETAINER_FILTERS)

    def test_every_search_stays_within_hubspots_five_groups(self):
        for name, filters in SEARCH_QUERIES:
            with self.subTest(search=name):
                groups = search_body(None, filters)["filterGroups"]
                self.assertLessEqual(len(groups), HUBSPOT_MAX_FILTER_GROUPS)

    def test_active_retainer_is_a_copied_property(self):
        self.assertIn("active_retainer", HUBSPOT_EXPERT_PROPERTIES)


class TestSigns(unittest.TestCase):

    def test_signs_for_each_sign_alone_and_together(self):
        self.assertEqual(expert_signs({"attorney_type": "corporate"}), ["expert_type"])
        self.assertEqual(expert_signs({"expert_bio": "a bio"}), ["bio"])
        self.assertEqual(expert_signs({"cv": "a cv"}), ["cv"])
        self.assertEqual(expert_signs({"hourly_rate": "350"}), ["hourly_rate"])
        self.assertEqual(expert_signs({"referral_fee": "50"}), ["referral_fee"])
        self.assertEqual(expert_signs({"active_retainer": "true"}), ["retainer"])
        self.assertEqual(
            expert_signs({
                "attorney_type": "corporate",
                "expert_bio": "a bio",
                "cv": "a cv",
                "hourly_rate": "350",
                "referral_fee": "50",
                "active_retainer": "true",
            }),
            ["expert_type", "bio", "cv", "hourly_rate", "referral_fee", "retainer"],
        )
        self.assertEqual(expert_signs({"attorney_type": "litigation"}), [])

    def test_retainer_sign_only_when_hubspot_says_true(self):
        for value in ("true", "TRUE", " true ", True):
            with self.subTest(value=value):
                self.assertEqual(expert_signs({"active_retainer": value}), ["retainer"])
        for value in ("false", "", "  ", None, "yes", "1", False, 1):
            with self.subTest(value=value):
                self.assertEqual(expert_signs({"active_retainer": value}), [])

    def test_spaces_only_is_no_sign(self):
        signs = expert_signs({
            "attorney_type": "   ",
            "expert_bio": "   ",
            "cv": "\t ",
            "hourly_rate": " ",
            "referral_fee": "\n",
        })

        self.assertEqual(signs, [])


class TestExpertRow(unittest.TestCase):

    def test_email_trimmed_and_lower_case(self):
        row, error = expert_row(record(email="  Ada@Example.COM "))

        self.assertIsNone(error)
        self.assertEqual(row["email"], "ada@example.com")

    def test_blank_email_is_null(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                row, error = expert_row(record(email=value))

                self.assertIsNone(error)
                self.assertIsNone(row["email"])

    def test_active_retainer_is_true_only_for_true(self):
        cases = (("true", True), (" TRUE ", True), (True, True), ("false", False), ("", False),
                 (None, False), ("yes", False), (False, False), (1, False))
        for value, expected in cases:
            with self.subTest(value=value):
                row, error = expert_row(record(active_retainer=value))

                self.assertIsNone(error)
                self.assertIs(row["active_retainer"], expected)

    def test_rates_from_text(self):
        row, error = expert_row(record(hourly_rate="350", referral_fee=" 12.5 "))

        self.assertIsNone(error)
        self.assertEqual(row["hourly_rate"], Decimal(350))
        self.assertEqual(row["referral_fee"], Decimal("12.5"))
        self.assertEqual(row["bad_numbers"], 0)

    def test_rate_that_is_no_number_is_null_and_counted(self):
        row, error = expert_row(record(hourly_rate="ask us", referral_fee=""))

        self.assertIsNone(error)
        self.assertIsNone(row["hourly_rate"])
        self.assertIsNone(row["referral_fee"])
        self.assertEqual(row["bad_numbers"], 1)

    def test_nan_and_infinity_are_no_number(self):
        for value in ("NaN", "Infinity", "-inf"):
            with self.subTest(value=value):
                row, error = expert_row(record(hourly_rate=value, referral_fee=value))

                self.assertIsNone(error)
                self.assertIsNone(row["hourly_rate"])
                self.assertIsNone(row["referral_fee"])
                self.assertEqual(row["bad_numbers"], 2)

    def test_id_with_a_superscript_digit_is_named(self):
        row, error = expert_row(record(contact_id="\u00b2"))

        self.assertIsNone(row)
        self.assertEqual(error, "parse: contact has no id")

    def test_contact_without_id_is_named(self):
        for data in (
            record(contact_id=None),
            record(contact_id="not-a-number"),
            record(contact_id=""),
        ):
            with self.subTest(data=data.get("id")):
                row, error = expert_row(data)

                self.assertIsNone(row)
                self.assertEqual(error, "parse: contact has no id")

    def test_nul_and_lone_surrogate_are_made_storable_in_columns_and_jsonb(self):
        data = record(
            firstname="Ada\x00",
            expert_bio="hi \ud83d",
            cv="a\x00b",
        )
        data["properties"]["note\x00"] = "hi \ud83d"

        row, error = expert_row(data)

        self.assertIsNone(error)
        self.assertEqual(row["first_name"], "Ada")
        self.assertEqual(row["expert_bio"], "hi ?")
        self.assertEqual(row["cv"], "ab")
        self.assertEqual(row["properties"]["note"], "hi ?")
        for value in (row["first_name"], row["expert_bio"], row["cv"],
                      str(row["properties"])):
            self.assertNotIn("\x00", value)


class TestPage(unittest.TestCase):

    def test_last_page_has_no_next(self):
        rows, total, next_after, error = page({
            "total": "1",
            "results": [record()],
        })

        self.assertIsNone(error)
        self.assertEqual(len(rows), 1)
        self.assertEqual(total, 1)
        self.assertIsNone(next_after)

        _, _, next_after, _ = page({
            "total": "2",
            "results": [],
            "paging": {"next": {"after": "200"}},
        })
        self.assertEqual(next_after, "200")

    def test_total_that_is_no_number_is_an_error(self):
        rows, total, next_after, error = page({"total": "many", "results": []})

        self.assertIsNone(rows)
        self.assertIsNone(total)
        self.assertIsNone(next_after)
        self.assertIn("total", error)

    def test_missing_results_is_an_error(self):
        rows, total, next_after, error = page({"total": "1"})

        self.assertIsNone(rows)
        self.assertIsNone(total)
        self.assertIsNone(next_after)
        self.assertIn("results", error)


class TestMissingProperties(unittest.TestCase):

    def test_missing_properties_are_listed(self):
        results = [{"name": "email"}, {"name": "cv"}, {"label": "no name"}]

        missing = missing_properties(results, ("email", "phone", "cv", "w9"))

        self.assertEqual(missing, ["phone", "w9"])


if __name__ == "__main__":
    unittest.main()
