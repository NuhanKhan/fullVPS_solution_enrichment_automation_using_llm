import json
import os
import unittest
from types import SimpleNamespace

from psycopg_pool import ConnectionPool

from enrichment.config import LOOKUP_PROVIDER
from enrichment.db import apply_schema
from enrichment.email_lookup import (
    build_lookup_messages,
    carry_earlier_lookups,
    email_check,
    fill_missing_emails,
    known_from_saved,
    lookup_email,
    merge_email,
    needs_lookup,
    parse_lookup_email,
)
from enrichment.pipeline import use_cached
from enrichment.store import load_extract, save_extract

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}
ALL_NAMED = {"all_named": True}


def attorney(first="Ana", last="Ruiz", email=None, phone=None, address=None):
    return {"first_name": first, "last_name": last, "email": email, "phone": phone, "address": address}


class TestNeedsLookup(unittest.TestCase):

    def test_named_attorney_with_email_is_never_looked_up(self):
        self.assertFalse(needs_lookup(attorney(email="ana@firm.com"), {"expert_fit": "strong_fit"}, ALL_NAMED))

    def test_named_attorney_with_no_email_on_a_fit_case_is_looked_up(self):
        self.assertTrue(needs_lookup(attorney(), {"expert_fit": "strong_fit"}, RULE))
        self.assertTrue(needs_lookup(attorney(), {"expert_fit": "possible_fit"}, RULE))

    def test_attorney_on_a_not_fit_case_is_not_looked_up(self):
        self.assertFalse(needs_lookup(attorney(), {"expert_fit": "not_fit"}, RULE))

    def test_unnamed_attorney_is_never_looked_up_even_with_all_named(self):
        self.assertFalse(needs_lookup(attorney(first=None, last=None), {"expert_fit": "not_fit"}, ALL_NAMED))

    def test_last_name_alone_is_enough_to_look_up(self):
        self.assertTrue(needs_lookup(attorney(first=None), {"expert_fit": "strong_fit"}, RULE))


class TestBuildLookupMessages(unittest.TestCase):

    def test_system_and_user_messages_are_filled(self):
        user_template = "Find {{first_name}} {{last_name}}. Law firm: {{firm}}. Address: {{address}}. Phone: {{phone}}."
        messages, error = build_lookup_messages("SYSTEM", user_template, attorney(phone="909-555-1234"), "Ruiz LLP")
        self.assertIsNone(error)
        self.assertEqual(messages, [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "Find Ana Ruiz. Law firm: Ruiz LLP. Address: unknown. Phone: 909-555-1234."},
        ])

    def test_missing_firm_is_written_as_unknown(self):
        messages, error = build_lookup_messages("S", "Law firm: {{firm}} {{first_name}}{{last_name}}{{address}}{{phone}}", attorney(), None)
        self.assertIsNone(error)
        self.assertTrue(messages[1]["content"].startswith("Law firm: unknown"))


class TestParseLookupEmail(unittest.TestCase):

    def test_found_email_is_returned(self):
        self.assertEqual(parse_lookup_email('{"emails": ["ana@ruizlaw.com"]}'), ("ana@ruizlaw.com", None))

    def test_email_is_trimmed_and_lowercased(self):
        self.assertEqual(parse_lookup_email('{"emails": [" Ana@RuizLaw.com "]}'), ("ana@ruizlaw.com", None))

    def test_null_email_means_not_found(self):
        self.assertEqual(parse_lookup_email('{"emails": [null]}'), ("", None))

    def test_first_valid_email_wins(self):
        self.assertEqual(parse_lookup_email('{"emails": [null, "not an email", "ana@ruizlaw.com"]}'), ("ana@ruizlaw.com", None))

    def test_mailto_prefix_is_removed(self):
        self.assertEqual(parse_lookup_email('{"emails": ["mailto:ana@ruizlaw.com"]}'), ("ana@ruizlaw.com", None))

    def test_cloudflare_protected_placeholder_means_not_found(self):
        # Real reply seen for a firm whose site hides emails behind Cloudflare
        self.assertEqual(parse_lookup_email('{"emails":["mailto:[email\u00a0protected]"]}'), ("", None))

    def test_reply_wrapped_in_fences_is_read(self):
        self.assertEqual(parse_lookup_email('```json\n{"emails": ["ana@ruizlaw.com"]}\n```'), ("ana@ruizlaw.com", None))

    def test_reply_without_emails_list_returns_error(self):
        result, error = parse_lookup_email('{"email": "ana@ruizlaw.com"}')
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_reply_that_is_not_json_returns_error(self):
        result, error = parse_lookup_email("I could not find it.")
        self.assertIsNone(result)
        self.assertIsNotNone(error)


class TestMergeEmail(unittest.TestCase):

    def test_only_email_is_overwritten(self):
        original = {**attorney(phone="555"), "search_query": "q", "needs_email_search": True}
        result = merge_email(original, "ana@ruizlaw.com")
        self.assertEqual(result, {**original, "email": "ana@ruizlaw.com"})

    def test_original_attorney_is_not_modified(self):
        original = attorney()
        merge_email(original, "ana@ruizlaw.com")
        self.assertIsNone(original["email"])


class TestEmailCheck(unittest.TestCase):

    def test_domain_containing_a_firm_name_word_matches(self):
        self.assertEqual(email_check("carter@zinn-law.com", "The Zinn Law Firm"), "domain matches firm")

    def test_domain_of_another_firm_does_not_match(self):
        # Seen on a real case: the lookup found co-counsel at another firm's domain (names made up)
        self.assertEqual(email_check("j.morrow@hartwellpartners.com", "Ellison Brandt Law, LLC"), "domain does not match firm")

    def test_generic_inbox_is_flagged_first(self):
        # Seen on a real case: the lookup returned the firm's general inbox (names made up)
        self.assertEqual(email_check("info@marlowlaw.com", "Marlow Law"), "generic inbox")

    def test_no_firm_name_cannot_be_compared(self):
        # Seen on a real case: no plaintiff_firm, and the lookup found a namesake abroad (names made up)
        self.assertEqual(email_check("pkent@northshorelegal.ca", None), "no firm to compare")

    def test_firm_made_only_of_common_words_cannot_be_compared(self):
        self.assertEqual(email_check("ana@ruizlaw.com", "The Law Firm, LLC"), "no firm to compare")

    def test_match_ignores_case(self):
        self.assertEqual(email_check("bialor@HKDLaw.com", "HKD LAW"), "domain matches firm")


EARLIER_FOUND = {"first_name": "Bo", "last_name": "Li", "email": "bo@ruizlaw.com", "phone": "555",
                 "search_query": "Bo Li Ruiz LLP", "email_source": "lookup",
                 "email_check": "domain matches firm", "needs_email_search": True}
EARLIER_NOT_FOUND = {"first_name": "Cy", "last_name": "Wu", "email": "", "search_query": "Cy Wu Ruiz LLP",
                     "email_source": "", "email_check": "", "needs_email_search": True}


class TestCarryEarlierLookups(unittest.TestCase):

    def test_found_email_of_the_same_attorney_is_carried_over(self):
        extract = {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None, "phone": "777"}]}

        result = carry_earlier_lookups(extract, {"attorneys": [EARLIER_FOUND]})

        attorney = result["attorneys"][0]
        self.assertEqual(attorney["email"], "bo@ruizlaw.com")
        self.assertEqual(attorney["search_query"], "Bo Li Ruiz LLP")
        self.assertEqual(attorney["email_source"], "lookup")
        self.assertEqual(attorney["email_check"], "domain matches firm")
        self.assertTrue(attorney["needs_email_search"])
        self.assertEqual(attorney["phone"], "777")

    def test_not_found_answer_is_carried_over_so_it_is_not_asked_again(self):
        extract = {"attorneys": [{"first_name": "Cy", "last_name": "Wu", "email": None}]}

        result = carry_earlier_lookups(extract, {"attorneys": [EARLIER_NOT_FOUND]})

        attorney = result["attorneys"][0]
        self.assertEqual(attorney["search_query"], "Cy Wu Ruiz LLP")
        self.assertFalse(attorney["email"])
        self.assertEqual(attorney["email_source"], "")

    def test_email_printed_in_the_complaint_wins(self):
        extract = {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": "bo@doc.com"}]}

        result = carry_earlier_lookups(extract, {"attorneys": [EARLIER_FOUND]})

        self.assertEqual(result["attorneys"][0], {"first_name": "Bo", "last_name": "Li", "email": "bo@doc.com"})

    def test_earlier_attorney_that_was_never_asked_is_not_carried(self):
        earlier = {"first_name": "Bo", "last_name": "Li", "email": "bo@doc.com", "search_query": ""}
        extract = {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None}]}

        result = carry_earlier_lookups(extract, {"attorneys": [earlier]})

        self.assertEqual(result["attorneys"][0], {"first_name": "Bo", "last_name": "Li", "email": None})

    def test_names_match_without_case_and_outer_spaces(self):
        extract = {"attorneys": [{"first_name": " BO", "last_name": "li ", "email": None}]}

        result = carry_earlier_lookups(extract, {"attorneys": [EARLIER_FOUND]})

        self.assertEqual(result["attorneys"][0]["email"], "bo@ruizlaw.com")

    def test_another_name_is_not_carried(self):
        extract = {"attorneys": [{"first_name": "Bo", "last_name": "Lim", "email": None},
                                 {"first_name": "Al", "last_name": "Li", "email": None}]}

        result = carry_earlier_lookups(extract, {"attorneys": [EARLIER_FOUND]})

        for attorney in result["attorneys"]:
            self.assertIsNone(attorney["email"])
            self.assertNotIn("search_query", attorney)

    def test_inputs_are_not_changed(self):
        attorney = {"first_name": "Bo", "last_name": "Li", "email": None}
        extract = {"attorneys": [attorney], "expert_fit": "strong_fit"}
        earlier = {"attorneys": [dict(EARLIER_FOUND)]}

        result = carry_earlier_lookups(extract, earlier)

        self.assertEqual(attorney, {"first_name": "Bo", "last_name": "Li", "email": None})
        self.assertEqual(earlier, {"attorneys": [EARLIER_FOUND]})
        self.assertEqual(result["expert_fit"], "strong_fit")

    def test_no_earlier_answer_leaves_the_extract_as_it_is(self):
        extract = {"attorneys": [{"first_name": "Bo", "last_name": "Li", "email": None}]}

        for earlier in (None, {}, {"attorneys": None}):
            with self.subTest(earlier=earlier):
                self.assertEqual(carry_earlier_lookups(extract, earlier), extract)


class TestFillMissingEmailsWithLookupOff(unittest.TestCase):

    def test_no_lookup_runs_and_attorneys_are_still_marked(self):
        extract = {
            "expert_fit": "strong_fit",
            "plaintiff_firm": "Ruiz LLP",
            "attorneys": [attorney(email="ana@ruizlaw.com"), attorney(first="Bo", last="Li")],
        }
        # client=None: any call to Perplexity would crash, so this proves none is made
        result, cost, errors = fill_missing_emails(None, "S", "U {{first_name}}", extract, lookup_enabled=False)
        self.assertEqual(cost, 0.0)
        self.assertEqual(errors, [])
        first, second = result["attorneys"]
        self.assertEqual(first["email_source"], "document")
        self.assertFalse(first["needs_email_search"])
        self.assertTrue(second["needs_email_search"])
        self.assertEqual(second["search_query"], "")
        self.assertEqual(second["email_source"], "")


class TestFillMissingEmailsKeepsTriedAttorneys(unittest.TestCase):

    def test_already_tried_attorney_is_not_looked_up_again_and_keeps_its_fields(self):
        tried = {
            **attorney(email=None),
            "needs_email_search": True,
            "search_query": "a question already asked",
            "email_source": "",
            "email_check": "",
        }
        extract = {"expert_fit": "strong_fit", "plaintiff_firm": "Ruiz LLP", "attorneys": [tried]}

        # client=None: a lookup would crash, so this proves the tried attorney is not asked again
        result, cost, errors = fill_missing_emails(None, "S", "U {{first_name}}", extract, True, RULE)

        self.assertEqual(cost, 0.0)
        self.assertEqual(errors, [])
        self.assertEqual(result["attorneys"][0], tried)


class FakeUsage:

    def __init__(self, cost: float):
        self.cost = cost


class FakeMessage:

    def __init__(self, content: str):
        self.content = content


class FakeChoice:

    def __init__(self, content: str):
        self.message = FakeMessage(content)


class FakeResponse:

    def __init__(self, content: str, cost: float):
        self.choices = [FakeChoice(content)]
        self.usage = FakeUsage(cost)
        self.provider = "Perplexity"


class FakeCompletions:

    def __init__(self):
        self.calls = 0
        self.requests = []

    def create(self, **kwargs) -> FakeResponse:
        self.calls += 1
        self.requests.append(kwargs)
        return FakeResponse(json.dumps({"emails": ["bo@ruizlaw.com"]}), 0.01)


class FakeOpenRouter:

    def __init__(self):
        self.chat = SimpleNamespace(completions=FakeCompletions())

    @property
    def calls(self) -> int:
        return self.chat.completions.calls


class TestLookupEmail(unittest.TestCase):

    def test_lookup_uses_the_lookup_rules(self):
        client = FakeOpenRouter()

        email, cost, meta, error = lookup_email(client, [{"role": "user", "content": "find the email"}])

        self.assertIsNone(error)
        self.assertEqual(email, "bo@ruizlaw.com")
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(meta["provider"], "Perplexity")
        self.assertEqual(client.chat.completions.requests[0]["extra_body"], {"provider": LOOKUP_PROVIDER})

    def test_lookup_sends_no_limit(self):
        client = FakeOpenRouter()

        lookup_email(client, [{"role": "user", "content": "find the email"}])

        self.assertNotIn("max_tokens", client.chat.completions.requests[0])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestOwedLookupWithDatabase(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)

    def tearDown(self):
        self.pool.close()

    def test_owed_lookup_pays_only_for_the_untried_attorney(self):
        url = "https://example.com/complaint.pdf"
        tried = {
            **attorney(email=None),
            "needs_email_search": True,
            "search_query": "a question already asked",
            "email_source": "",
            "email_check": "",
        }
        untried = {
            **attorney(first="Bo", last="Li"),
            "needs_email_search": True,
            "search_query": "",
            "email_source": "",
            "email_check": "",
        }
        entry = {
            "url": url,
            "expert": "expert-a",
            "prompt_version": "v1",
            "source": "native",
            "cost": 0.0,
            "email_lookup": True,
            "extract": {"expert_fit": "strong_fit", "plaintiff_firm": "Ruiz LLP",
                        "attorneys": [tried, untried]},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        cached, error = load_extract(self.pool, "expert-a", url)
        self.assertIsNone(error)

        prompts = {
            "expert_version": "v1",
            "lookup_system": "S",
            "lookup_user": "{{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
            "lookup_rule": RULE,
        }
        row = {"row_index": 2, "Complaint Link": url}
        client = FakeOpenRouter()

        output_rows, cost = use_cached(self.pool, client, prompts, "expert-a", row, cached, True)

        self.assertEqual(client.calls, 1)
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(output_rows[0]["search_query"], "a question already asked")
        self.assertEqual(output_rows[0]["attorney_email"], "")
        self.assertEqual(output_rows[1]["attorney_email"], "bo@ruizlaw.com")



class ReplyCompletions:
    """Answers every lookup with the same reply text and counts the calls."""

    def __init__(self, content: str, cost: float = 0.01):
        self.content = content
        self.cost = cost
        self.calls = 0

    def create(self, **kwargs) -> FakeResponse:
        self.calls += 1
        return FakeResponse(self.content, self.cost)


class ReplyClient:

    def __init__(self, content: str = '{"emails": ["bo@ruizlaw.com"]}'):
        self.chat = SimpleNamespace(completions=ReplyCompletions(content))

    @property
    def calls(self) -> int:
        return self.chat.completions.calls


def extract_for(att: dict, fit: str = "strong_fit") -> dict:
    return {"expert_fit": fit, "plaintiff_firm": "Ruiz LLP", "attorneys": [dict(att)]}


def processed_attorney(att: dict, email: str | None = None,
                       search_query: str = "a question already asked",
                       email_source: str = "", email_check: str = "") -> dict:
    return {
        **att,
        "email": email,
        "needs_email_search": True,
        "search_query": search_query,
        "email_source": email_source,
        "email_check": email_check,
    }


class TestKnownEmailsAcrossExperts(unittest.TestCase):

    def run_fill(self, client, extract: dict, known: dict | None, rule: dict = RULE,
                 enabled: bool = True):
        return fill_missing_emails(client, "S",
                                   "U {{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
                                   extract, enabled, rule, known=known)

    def test_attorney_is_looked_up_once_for_two_experts(self):
        known = {}
        client = ReplyClient()

        first, first_cost, first_errors = self.run_fill(client, extract_for(attorney()), known)
        second, second_cost, second_errors = self.run_fill(client, extract_for(attorney()), known)

        self.assertEqual(first_errors, [])
        self.assertEqual(second_errors, [])
        self.assertEqual(client.calls, 1)
        self.assertAlmostEqual(first_cost, 0.01)
        self.assertEqual(second_cost, 0.0)
        self.assertEqual(second["attorneys"][0]["email"], "bo@ruizlaw.com")
        self.assertEqual(second["attorneys"][0]["search_query"],
                         first["attorneys"][0]["search_query"])
        self.assertEqual(second["attorneys"][0]["email_source"], "lookup")
        self.assertEqual(first["attorneys"][0]["email_check"], "domain matches firm")
        self.assertEqual(second["attorneys"][0]["email_check"], "domain matches firm")

    def test_not_found_is_known_too(self):
        known = {}
        client = ReplyClient('{"emails": []}')

        first, _cost, _errors = self.run_fill(client, extract_for(attorney()), known)
        second, second_cost, _errors = self.run_fill(client, extract_for(attorney()), known)

        self.assertEqual(client.calls, 1)
        self.assertEqual(second_cost, 0.0)
        self.assertIn(("ana", "ruiz"), known)
        self.assertIsNone(second["attorneys"][0]["email"])
        self.assertEqual(second["attorneys"][0]["search_query"],
                         first["attorneys"][0]["search_query"])

    def test_failed_lookup_is_not_known(self):
        known = {}
        client = ReplyClient("I could not find it.")

        _first, _cost, first_errors = self.run_fill(client, extract_for(attorney()), known)
        _second, _cost, second_errors = self.run_fill(client, extract_for(attorney()), known)

        self.assertNotEqual(first_errors, [])
        self.assertNotEqual(second_errors, [])
        self.assertNotIn(("ana", "ruiz"), known)
        self.assertEqual(client.calls, 2)

    def test_saved_answer_of_another_expert_is_used(self):
        saved = processed_attorney(attorney(), email="bo@ruizlaw.com",
                                   email_source="lookup", email_check="domain matches firm")
        known = known_from_saved([{"attorneys": [saved]}])
        client = ReplyClient()

        result, cost, errors = self.run_fill(client, extract_for(attorney()), known)

        self.assertEqual(errors, [])
        self.assertEqual(client.calls, 0)
        self.assertEqual(cost, 0.0)
        self.assertEqual(result["attorneys"][0]["email"], "bo@ruizlaw.com")
        self.assertEqual(result["attorneys"][0]["email_check"], "domain matches firm")
        self.assertEqual(result["attorneys"][0]["search_query"], saved["search_query"])

    def test_email_wins_over_a_blank_answer(self):
        blank = processed_attorney(attorney(), search_query="asked of the first expert")
        found = processed_attorney(attorney(), email="bo@ruizlaw.com", email_source="lookup",
                                   search_query="asked of another expert")
        saved = {"attorneys": [blank]}

        known_after = known_from_saved([saved, {"attorneys": [found]}])
        known_before = known_from_saved([{"attorneys": [found]}, saved])

        self.assertEqual(known_after[("ana", "ruiz")]["email"], "bo@ruizlaw.com")
        self.assertEqual(known_before[("ana", "ruiz")]["email"], "bo@ruizlaw.com")

    def test_first_saved_email_is_kept(self):
        one = processed_attorney(attorney(), email="first@ruizlaw.com", email_source="lookup")
        two = processed_attorney(attorney(), email="second@ruizlaw.com", email_source="lookup")

        known = known_from_saved([{"attorneys": [one]}, {"attorneys": [two]}])

        self.assertEqual(known[("ana", "ruiz")]["email"], "first@ruizlaw.com")

    def test_names_are_compared_without_spaces_and_case(self):
        saved = processed_attorney({**attorney(), "first_name": " ANA ", "last_name": " RUIZ "},
                                   email="bo@ruizlaw.com", email_source="lookup")

        self.assertEqual(list(known_from_saved([{"attorneys": [saved]}])), [("ana", "ruiz")])

    def test_attorney_nobody_asked_about_is_not_known(self):
        # An email printed in the complaint was never looked up, and an attorney of a not-fit case
        # was not looked up either: neither is an answer.
        printed = processed_attorney(attorney(), email="bo@ruizlaw.com", email_source="document",
                                     search_query="")
        self.assertEqual(known_from_saved([{"attorneys": [printed]}]), {})

    def test_saved_answer_without_attorneys_is_skipped(self):
        self.assertEqual(known_from_saved([{}, {"attorneys": None}]), {})

    def test_short_last_name_is_not_a_key(self):
        short = processed_attorney(attorney(last="O"))
        known = known_from_saved([{"attorneys": [short]}])
        client = ReplyClient()

        result, _cost, _errors = self.run_fill(client, extract_for(attorney(last="O")), known)

        self.assertEqual(known, {})
        self.assertEqual(client.calls, 1)
        self.assertEqual(result["attorneys"][0]["email"], "bo@ruizlaw.com")

    def test_lookup_rules_per_expert_still_decide(self):
        known = {}
        client = ReplyClient()

        first, _cost, _errors = self.run_fill(client, extract_for(attorney(), fit="not_fit"), known, RULE)
        second, _cost, _errors = self.run_fill(client, extract_for(attorney(), fit="not_fit"),
                                               known, ALL_NAMED)

        self.assertEqual(client.calls, 1)
        self.assertIsNone(first["attorneys"][0]["email"])
        self.assertEqual(second["attorneys"][0]["email"], "bo@ruizlaw.com")

    def test_without_known_everything_is_as_before(self):
        client = ReplyClient()

        first, first_cost, _errors = self.run_fill(client, extract_for(attorney()), None)
        second, second_cost, _errors = self.run_fill(client, extract_for(attorney()), None)

        self.assertEqual(client.calls, 2)
        self.assertAlmostEqual(first_cost, 0.01)
        self.assertAlmostEqual(second_cost, 0.01)
        self.assertEqual(first["attorneys"][0]["email"], "bo@ruizlaw.com")
        self.assertEqual(second["attorneys"][0]["email"], "bo@ruizlaw.com")
        self.assertEqual(first["attorneys"][0]["needs_email_search"], True)
        self.assertEqual(first["attorneys"][0]["email_source"], "lookup")
