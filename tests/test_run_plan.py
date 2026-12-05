import os
import unittest

from psycopg_pool import ConnectionPool

from enrichment.config import (
    ESTIMATED_COST_PER_ROW,
    ESTIMATED_LLM_COST_PER_ROW,
    MISTRAL_OCR_COST_PER_PAGE,
    NON_PDF_HOSTS,
)
from enrichment.db import apply_schema
from enrichment.pipeline import plan_rows
from enrichment.run_plan import (
    count_statuses,
    estimate_cost,
    estimate_cost_lanes,
    is_non_pdf_link,
    lookup_still_owed,
    ocr_page_cost,
    plan_message,
    prompt_change_error,
    retry_row_estimate,
    row_status,
    scan_not_read_message,
)
from enrichment.store import save_extract

CURRENT = "a3f9c1d2e4b5"
FIT = "expert_fit"
DEFAULT_RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}
SEDLIK_RULE = {"field": "expert_fit", "values": ["high", "medium"]}
ALL_NAMED = {"all_named": True}

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
TEST_DB_POOL_SIZE = 2
DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"
LINK = "Complaint Link"


def attorney(first="Ana", last="Ruiz", email=None, search_query=""):
    return {"first_name": first, "last_name": last, "email": email, "search_query": search_query}


def cached(attorneys=None, fit="strong_fit", prompt_version=CURRENT, email_lookup=True):
    if attorneys is None:
        attorneys = [attorney(search_query="already tried")]
    return {
        "prompt_version": prompt_version,
        "email_lookup": email_lookup,
        "extract": {"expert_fit": fit, "attorneys": attorneys},
    }


class TestScanNotReadMessage(unittest.TestCase):

    def test_the_rows_are_counted_and_none_says_nothing(self):
        self.assertIsNone(scan_not_read_message(0))
        self.assertIn("1 row was left out", scan_not_read_message(1))
        self.assertIn("7 rows were left out", scan_not_read_message(7))


class TestLookupStillOwed(unittest.TestCase):

    def test_saved_answer_from_an_older_rule_is_owed_a_lookup(self):
        entry = cached(prompt_version=CURRENT, email_lookup=True, attorneys=[attorney()])
        entry["extract"]["expert_fit"] = "high"
        self.assertTrue(lookup_still_owed(entry, True, SEDLIK_RULE))

    def test_saved_answer_with_all_lookups_tried_is_not_owed(self):
        entry = cached(attorneys=[attorney(search_query="already tried")])
        self.assertFalse(lookup_still_owed(entry, True, DEFAULT_RULE))

    def test_not_fit_answer_is_not_owed_under_the_default_rule(self):
        entry = cached(fit="not_fit")
        self.assertFalse(lookup_still_owed(entry, True, DEFAULT_RULE))

    def test_nothing_is_owed_while_lookup_is_off(self):
        self.assertFalse(lookup_still_owed(cached(), False, DEFAULT_RULE))

    def test_an_all_named_rule_owes_the_lookup_even_on_a_not_fit_case(self):
        entry = cached(fit="not_fit", attorneys=[attorney()])
        self.assertTrue(lookup_still_owed(entry, True, ALL_NAMED))

    def test_an_attorney_with_an_email_is_not_owed_a_lookup(self):
        entry = cached(attorneys=[attorney(email="ana@ruizlaw.com")])
        self.assertFalse(lookup_still_owed(entry, True, ALL_NAMED))


class TestRowStatus(unittest.TestCase):

    def test_no_cache_entry_is_new(self):
        self.assertEqual(row_status(None, CURRENT, True, DEFAULT_RULE), "new")

    def test_entry_from_the_current_prompt_is_cached(self):
        entry = cached()
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE), "cached")

    def test_entry_from_another_prompt_is_prompt_changed(self):
        entry = cached(prompt_version="000000000000")
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE), "prompt changed")

    def test_entry_without_a_version_cannot_be_trusted_and_is_prompt_changed(self):
        entry = cached()
        del entry["prompt_version"]
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE), "prompt changed")

    def test_current_entry_that_skipped_its_lookup_is_lookup_owed(self):
        entry = cached(attorneys=[attorney()], email_lookup=False)
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE), "lookup owed")

    def test_prompt_change_wins_over_an_owed_lookup(self):
        entry = cached(prompt_version="000000000000", email_lookup=False)
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE), "prompt changed")

    def test_saved_answer_wins_over_no_pdf(self):
        entry = cached()
        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE,
                                    "https://formsite.com/a", NON_PDF_HOSTS), "cached")

    def test_saved_answer_without_fit_counts_as_new(self):
        entry = cached()
        del entry["extract"]["expert_fit"]

        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE, fit_field=FIT), "new")

    def test_saved_answer_without_fit_counts_as_new_even_with_an_old_prompt(self):
        entry = cached(prompt_version="000000000000")
        del entry["extract"]["expert_fit"]

        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE, fit_field=FIT), "new")

    def test_saved_answer_with_a_blank_fit_counts_as_new(self):
        for value in ("", None, "null", "unknown"):
            entry = cached(fit=value)
            with self.subTest(fit=value):
                self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE, fit_field=FIT), "new")

    def test_saved_answer_of_an_expert_without_fit_field_is_still_used(self):
        entry = cached()
        del entry["extract"]["expert_fit"]

        self.assertEqual(row_status(entry, CURRENT, True, DEFAULT_RULE, fit_field=None), "cached")

    def test_formsite_link_is_no_pdf_and_costs_nothing(self):
        url = "https://formsite.com/form/123"
        status = row_status(None, CURRENT, True, DEFAULT_RULE, url, NON_PDF_HOSTS)
        self.assertEqual(status, "no pdf")
        self.assertAlmostEqual(estimate_cost(count_statuses([status]), "redo", 0.015), 0.0)

    def test_subdomain_of_a_non_pdf_host_counts(self):
        self.assertTrue(is_non_pdf_link("https://files.formsite.com/form/123", NON_PDF_HOSTS))

    def test_host_name_inside_a_query_string_does_not_count(self):
        self.assertFalse(is_non_pdf_link("https://pdfserver.amlaw.com/x?ref=formsite.com", NON_PDF_HOSTS))


class TestNonPdfLink(unittest.TestCase):

    def test_malformed_link_is_not_a_non_pdf_link(self):
        for url in ("http://[Link]/x", "http://[", "https://", "http:///path", "", "not a link"):
            with self.subTest(url=url):
                self.assertFalse(is_non_pdf_link(url, NON_PDF_HOSTS))

    def test_host_with_port_or_user_still_counts(self):
        self.assertTrue(is_non_pdf_link("https://fs8.formsite.com:443/a", NON_PDF_HOSTS))
        self.assertTrue(is_non_pdf_link("https://u@fs8.formsite.com/a", NON_PDF_HOSTS))

    def test_host_compare_ignores_case(self):
        self.assertTrue(is_non_pdf_link("https://FS8.Formsite.COM/a", NON_PDF_HOSTS))


class TestCountStatuses(unittest.TestCase):

    def test_every_status_is_present_even_at_zero(self):
        self.assertEqual(count_statuses(["new", "cached", "new", "no pdf"]),
                         {"new": 2, "cached": 1, "prompt changed": 0, "lookup owed": 0, "no pdf": 1})


class TestEstimateCost(unittest.TestCase):

    def test_new_and_prompt_changed_rows_are_priced_cached_rows_are_free(self):
        counts = {"new": 2, "cached": 50, "prompt changed": 3, "lookup owed": 4, "no pdf": 9}
        self.assertAlmostEqual(estimate_cost(counts, "redo", 0.012), 0.06)

    def test_keep_old_leaves_prompt_changed_rows_out_of_the_estimate(self):
        counts = {"new": 2, "cached": 50, "prompt changed": 3, "lookup owed": 4, "no pdf": 9}
        self.assertAlmostEqual(estimate_cost(counts, "keep", 0.012), 0.024)


class TestPromptChangeError(unittest.TestCase):

    def test_changed_rows_stop_the_run_by_default(self):
        counts = {"new": 0, "cached": 0, "prompt changed": 5, "lookup owed": 0, "no pdf": 0}
        error = prompt_change_error(counts, "stop")
        self.assertIn("--redo-changed", error)
        self.assertIn("--keep-old", error)

    def test_redo_or_keep_lets_the_run_go_on(self):
        counts = {"new": 0, "cached": 0, "prompt changed": 5, "lookup owed": 0, "no pdf": 0}
        self.assertIsNone(prompt_change_error(counts, "redo"))
        self.assertIsNone(prompt_change_error(counts, "keep"))

    def test_no_changed_rows_never_stops(self):
        counts = {"new": 3, "cached": 1, "prompt changed": 0, "lookup owed": 0, "no pdf": 0}
        self.assertIsNone(prompt_change_error(counts, "stop"))


class TestPlanMessage(unittest.TestCase):

    def test_names_every_count_the_version_and_the_estimate(self):
        counts = {"new": 8, "cached": 60, "prompt changed": 180, "lookup owed": 2, "no pdf": 0}
        message = plan_message(counts, CURRENT, "redo", 2.256)
        for text in ("250 rows", "60 cached", "180 prompt changed", "8 new", "2 lookup owed", CURRENT, "$2.26"):
            self.assertIn(text, message)

    def test_plan_message_lists_no_pdf_rows(self):
        counts = {"new": 1, "cached": 2, "prompt changed": 0, "lookup owed": 0, "no pdf": 3}
        message = plan_message(counts, CURRENT, "redo", 0.015)
        self.assertIn("3 no pdf", message)

    def test_keep_old_rows_are_not_priced(self):
        counts = {"new": 1, "cached": 0, "prompt changed": 180, "lookup owed": 0, "no pdf": 0}
        message = plan_message(counts, CURRENT, "keep", 0.012)
        self.assertIn("kept as they are", message)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestPlanRowsWithDatabase(unittest.TestCase):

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

    def test_plan_rows_survives_a_malformed_link(self):
        selected = [
            {"row_index": 2, LINK: "https://example.com/one.pdf"},
            {"row_index": 3, LINK: "http://[Link]/x"},
            {"row_index": 4, LINK: "https://example.com/two.pdf"},
        ]

        statuses = plan_rows(self.pool, selected, "expert-a", CURRENT, True, DEFAULT_RULE, NON_PDF_HOSTS)

        self.assertEqual(statuses, ["new", "new", "new"])

    def test_dry_run_counts_it_as_new(self):
        entry = {
            "url": "https://example.com/one.pdf",
            "expert": "expert-a",
            "prompt_version": CURRENT,
            "source": "native",
            "cost": 0.0,
            "email_lookup": True,
            "extract": {"attorneys": []},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)
        selected = [{"row_index": 2, LINK: "https://example.com/one.pdf"}]

        statuses = plan_rows(self.pool, selected, "expert-a", CURRENT, True, DEFAULT_RULE,
                             NON_PDF_HOSTS, FIT)

        self.assertEqual(statuses, ["new"])


class TestEstimateCostLanes(unittest.TestCase):

    def test_a_native_only_row_is_priced_by_the_llm_alone(self):
        estimate = estimate_cost_lanes(
            ["new", "new", "new"], ["read", "read", "native_only"], "redo", 0.015, 0.0085,
        )

        self.assertAlmostEqual(estimate, 2 * 0.015 + 0.0085)

    def test_cached_rows_cost_nothing_and_prompt_changed_rows_follow_keep(self):
        statuses = ["cached", "prompt changed", "new"]
        lanes = ["read", "read", "native_only"]

        self.assertAlmostEqual(estimate_cost_lanes(statuses, lanes, "redo", 0.015, 0.0085), 0.0235)
        self.assertAlmostEqual(estimate_cost_lanes(statuses, lanes, "keep", 0.015, 0.0085), 0.0085)


class TestOcrPageCost(unittest.TestCase):

    def test_mistral_pages_keep_their_price_and_local_pages_are_free(self):
        self.assertAlmostEqual(ocr_page_cost("mistral"), MISTRAL_OCR_COST_PER_PAGE)
        self.assertEqual(ocr_page_cost("local"), 0.0)


class TestRetryEstimateLocalBackend(unittest.TestCase):

    def test_retry_estimate_counts_scan_pages_as_free_with_the_local_backend(self):
        self.assertAlmostEqual(
            retry_row_estimate("ocr: local OCR service not reachable at http://x", 84, "local"),
            ESTIMATED_LLM_COST_PER_ROW,
        )
        self.assertAlmostEqual(
            retry_row_estimate("ocr: 503 Service Unavailable", 84, "mistral"),
            84 * MISTRAL_OCR_COST_PER_PAGE + ESTIMATED_LLM_COST_PER_ROW,
        )
        self.assertEqual(
            retry_row_estimate("ocr: local OCR service not reachable at http://x", None, "local"),
            ESTIMATED_COST_PER_ROW,
        )
