import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.db import apply_schema
from enrichment.gate_store import (
    check_run,
    database_clock,
    load_campaign_experts,
    load_candidates,
    load_copy,
    load_history,
    load_retainers,
    load_run,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 2
DROP_TABLES = (
    "DROP TABLE IF EXISTS expert_contacts, hubspot_experts, "
    "smartlead_emails, smartlead_leads, smartlead_campaigns, "
    "job_steps, jobs, runs, extracts, ocr_texts CASCADE"
)

MAIN_EXPERT = "expert_a"
PROMPT_EXPERT = "ariel_cohen_emergency_medicine"
SUB_EXPERT = "medilex_medical"
CHECK_TIME = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
RULES = {
    "default": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
}


def output_row(row_index: int, expert: str = MAIN_EXPERT, email: str = "ada@example.com",
               case_name: str = "Example Case Name", fit: str = "strong_fit",
               confidence: str = "80", **overrides) -> dict:
    row = {
        "row_index": row_index,
        "expert": expert,
        "attorney_email": email,
        "case_name_short": case_name,
        "expert_fit": fit,
        "confidence_score": confidence,
    }
    row.update(overrides)
    return row


def input_row(row_index: int, filed: str = "2026-01-01") -> dict:
    return {
        "row_index": row_index,
        "Complaint Link": f"https://example.com/{row_index}.pdf",
        "Date Filed": filed,
    }


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class GateDatabaseTest(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE,
                                   open=False)
        self.pool.open()
        self.pool.wait()
        self.addCleanup(self.pool.close)
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.next_map_id = 1

    def add_run(self, status="finished", expert=MAIN_EXPERT) -> int:
        with self.pool.connection() as conn:
            return conn.execute(
                "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, settings, status) "
                "VALUES ('sheet', 'in', 'out', %s, %s, %s) RETURNING id",
                (expert, Jsonb({}), status),
            ).fetchone()[0]

    def add_job(self, run_id: int, row_index: int, output_rows, status="done",
                input_row_value=None, error=None) -> int:
        with self.pool.connection() as conn:
            return conn.execute(
                "INSERT INTO jobs (run_id, row_index, input_row, output_rows, status, error) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (run_id, row_index, Jsonb(input_row_value if input_row_value is not None
                                          else input_row(row_index)),
                 Jsonb(output_rows) if output_rows is not None else None, status, error),
            ).fetchone()[0]

    def add_campaign(self, campaign_id: int, client_id=None, copied_at=None) -> None:
        with self.pool.connection() as conn:
            if copied_at is None:
                conn.execute(
                    "INSERT INTO smartlead_campaigns (id, name, client_id) VALUES (%s, %s, %s)",
                    (campaign_id, f"campaign {campaign_id}", client_id),
                )
            else:
                conn.execute(
                    "INSERT INTO smartlead_campaigns (id, name, client_id, copied_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (campaign_id, f"campaign {campaign_id}", client_id, copied_at),
                )

    def add_lead(self, email: str, campaign_id: int = 1, status="ACTIVE", category=None,
                 is_unsubscribed=False, custom_fields=None, copied_at=None) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO smartlead_leads (map_id, campaign_id, lead_id, email, status, "
                "category, is_unsubscribed, custom_fields, copied_at) "
                "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, coalesce(%s::timestamptz, now()))",
                (self.next_map_id, campaign_id, email, status, category, is_unsubscribed,
                 Jsonb(custom_fields or {}), copied_at),
            )
        self.next_map_id += 1

    def add_email(self, stats_id: str, email: str, campaign_id: int = 1,
                  sent_time=CHECK_TIME - timedelta(days=30), subject="", body="",
                  lead_category=None, is_unsubscribed=False, is_bounced=False,
                  sender_bounce=False, copied_at=None) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO smartlead_emails (stats_id, campaign_id, lead_email, subject, body, "
                "lead_category, sent_time, is_unsubscribed, is_bounced, sender_bounce, copied_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "coalesce(%s::timestamptz, now()))",
                (stats_id, campaign_id, email, subject, body, lead_category, sent_time,
                 is_unsubscribed, is_bounced, sender_bounce, copied_at),
            )

    def add_history(self, copied_at=None) -> None:
        self.add_campaign(1, copied_at=copied_at)
        self.add_lead("ada@example.com", copied_at=copied_at)
        self.add_email("s1", "ada@example.com", copied_at=copied_at)

    def add_many_other_emails(self, count: int = 20000) -> None:
        with self.pool.connection() as conn, conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO smartlead_emails (stats_id, campaign_id, lead_email, subject, "
                    "body, sent_time, is_unsubscribed, is_bounced, sender_bounce) "
                    "VALUES (%s, 1, %s, 'other subject', 'other body', now(), false, false, false)",
                    [(f"other-{index}", f"other{index}@example.com") for index in range(count)],
                )

    def add_contact(self, contact_id: int, active_retainer: bool = False,
                    gone: bool = False) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO hubspot_experts (contact_id, active_retainer, gone_at) "
                "VALUES (%s, %s, %s)",
                (contact_id, active_retainer,
                 datetime(2026, 1, 1, tzinfo=UTC) if gone else None),
            )

    def add_link(self, expert: str, contact_id: int) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, %s)",
                (expert, contact_id),
            )


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestCopyAndHistory(GateDatabaseTest):

    def test_the_copy_reports_its_counts_worlds_and_time(self):
        self.add_campaign(1, client_id=None)
        self.add_campaign(2, client_id=99)
        self.add_lead("ada@example.com", campaign_id=1)
        self.add_lead("bob@example.com", campaign_id=1)
        self.add_email("s1", "ada@example.com", campaign_id=1)

        copy, error = load_copy(self.pool)

        self.assertIsNone(error)
        self.assertEqual(copy["campaigns"], 2)
        self.assertEqual(copy["leads"], 2)
        self.assertEqual(copy["emails"], 1)
        self.assertEqual(copy["worlds"], {1: "MAIN", 2: "SUB"})
        self.assertIsNotNone(copy["copied_at"].tzinfo)

    def test_history_holds_only_the_addresses_asked_for(self):
        self.add_history()
        self.add_many_other_emails()

        histories, error = load_history(self.pool, {"ada@example.com"}, {1: "MAIN"})

        self.assertIsNone(error)
        self.assertEqual(list(histories), ["ada@example.com"])
        self.assertEqual(len(histories["ada@example.com"]["emails"]), 1)
        self.assertEqual(histories["ada@example.com"]["emails"][0]["world"], "MAIN")
        self.assertEqual(len(histories["ada@example.com"]["leads"]), 1)

    def test_upper_case_and_spaces_in_addresses_are_matched(self):
        self.add_campaign(1)
        self.add_lead(" Ada@Example.COM ", custom_fields={"note": "Example Case Name"})
        self.add_email("s1", "ADA@EXAMPLE.COM ", subject="Example Case Name")

        histories, error = load_history(self.pool, {"ada@example.com"}, {1: "MAIN"})

        self.assertIsNone(error)
        self.assertEqual(len(histories["ada@example.com"]["leads"]), 1)
        self.assertEqual(len(histories["ada@example.com"]["emails"]), 1)

    def test_other_addresses_do_not_change_the_answer(self):
        self.add_history()
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2)])
        before, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})
        self.assertIsNone(error)

        self.add_many_other_emails()

        after, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(after["rows"], before["rows"])

    def test_the_database_clock_is_the_default_check_time(self):
        moment, error = database_clock(self.pool)

        self.assertIsNone(error)
        self.assertLess(abs((datetime.now(UTC) - moment).total_seconds()), 30)

    def test_the_newest_copied_at_of_the_three_tables_is_reported(self):
        self.add_campaign(1, copied_at=CHECK_TIME - timedelta(hours=48))
        self.add_lead("ada@example.com", copied_at=CHECK_TIME - timedelta(hours=1))
        self.add_email("s1", "ada@example.com", copied_at=CHECK_TIME - timedelta(hours=1))
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2)])

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertAlmostEqual(report["copy_age_hours"], 1, places=3)

    def test_every_query_has_a_statement_timeout(self):
        self.add_history()
        self.add_many_other_emails()
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2)])

        with patch("enrichment.gate_store.GATE_STATEMENT_TIMEOUT", "1ms"):
            report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(report)
        self.assertTrue(error.startswith("db:"), error)

    def test_campaign_experts_are_loaded_from_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "campaign_experts.json"
            path.write_text(json.dumps({"7": "expert_a"}), encoding="utf-8")

            mapping, error = load_campaign_experts(str(path))

        self.assertIsNone(error)
        self.assertEqual(mapping, {"7": "expert_a"})

    def test_campaign_experts_must_be_an_object(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "campaign_experts.json"
            path.write_text("[]", encoding="utf-8")

            mapping, error = load_campaign_experts(str(path))

        self.assertIsNone(mapping)
        self.assertTrue(error.startswith("gate:"), error)

    def test_a_broken_campaign_experts_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "campaign_experts.json"
            path.write_text("{not json", encoding="utf-8")

            mapping, error = load_campaign_experts(str(path))

        self.assertIsNone(mapping)
        self.assertTrue(error.startswith("gate:"), error)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunAndCandidates(GateDatabaseTest):

    def test_a_missing_run_is_named(self):
        report, error = check_run(self.pool, 12345, CHECK_TIME, RULES, {})

        self.assertIsNone(report)
        self.assertEqual(error, "gate: run 12345 does not exist")

    def test_a_running_or_stopped_run_is_not_finished(self):
        for status in ("running", "stopped"):
            with self.subTest(status=status):
                run_id = self.add_run(status=status)
                report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})
                self.assertIsNone(report)
                self.assertEqual(error, f"gate: run {run_id} is not finished")

    def test_an_empty_history_is_refused(self):
        run_id = self.add_run()

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(report)
        self.assertEqual(error, "gate: no mailing history copied")

    def test_a_copy_with_no_emails_is_refused(self):
        self.add_campaign(1)
        self.add_lead("ada@example.com")
        run_id = self.add_run()

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(report)
        self.assertEqual(error, "gate: no mailing history copied")

    def test_a_match_run_gives_every_row_its_own_expert(self):
        run_id = self.add_run(expert="match")
        self.add_job(run_id, 2, [output_row(2, expert=MAIN_EXPERT),
                                 output_row(2, expert="expert_b")])

        candidates, skipped, error = load_candidates(self.pool, run_id, "match", RULES, {})

        self.assertIsNone(error)
        self.assertEqual(skipped, 0)
        self.assertEqual([row["expert"] for row in candidates], [MAIN_EXPERT, "expert_b"])

    def test_an_expert_without_a_prompt_is_judged_by_the_match(self):
        run_id = self.add_run(expert="match")
        self.add_job(run_id, 2, [output_row(2, expert="Pat Example", fit="", confidence="",
                                            match_fit="possible_fit", match_percent=71)])

        candidates, _, error = load_candidates(self.pool, run_id, "match", RULES, {})

        self.assertIsNone(error)
        self.assertEqual(candidates[0]["fit_value"], "possible_fit")
        self.assertEqual(candidates[0]["confidence"], 71)
        self.assertIs(candidates[0]["no_prompt"], True)

    def test_an_expert_with_a_prompt_keeps_its_own_verdict_over_the_match(self):
        run_id = self.add_run(expert="match")
        self.add_job(run_id, 2, [output_row(2, expert=PROMPT_EXPERT, fit="not_fit", confidence="55",
                                            match_fit="strong_fit", match_percent=99)])
        self.add_job(run_id, 3, [output_row(3, expert=PROMPT_EXPERT, fit="",
                                            match_fit="strong_fit", match_percent=99)])

        candidates, _, error = load_candidates(self.pool, run_id, "match", RULES, {})

        self.assertIsNone(error)
        self.assertEqual([row["fit_value"] for row in candidates], ["not_fit", ""])
        self.assertEqual(candidates[0]["confidence"], "55")
        self.assertNotIn("no_prompt", candidates[0])

    def test_a_row_nobody_fits_is_not_judged_by_the_match(self):
        run_id = self.add_run(expert="match")
        self.add_job(run_id, 2, [output_row(2, expert="", fit="", match_fit="strong_fit")])

        candidates, _, error = load_candidates(self.pool, run_id, "match", RULES, {})

        self.assertIsNone(error)
        self.assertNotIn("no_prompt", candidates[0])
        self.assertEqual(candidates[0]["fit_value"], "")

    def test_a_missing_prompts_folder_stops_the_check(self):
        run_id = self.add_run(expert="match")
        self.add_job(run_id, 2, [output_row(2)])

        with patch("enrichment.gate_store.prompt_keys", return_value=[]):
            candidates, _, error = load_candidates(self.pool, run_id, "match", RULES, {})

        self.assertIsNone(candidates)
        self.assertEqual(error, "gate: no expert prompts found")

    def test_failed_rows_and_purged_rows_are_left_out(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, download_error="download: no PDF")])
        self.add_job(run_id, 3, [output_row(3, extract_error="llm: refused")])
        self.add_job(run_id, 4, None)
        self.add_job(run_id, 5, [output_row(5)])

        candidates, skipped, error = load_candidates(self.pool, run_id, MAIN_EXPERT, RULES, {})

        self.assertIsNone(error)
        self.assertEqual([row["row"] for row in candidates], [5])
        self.assertEqual(skipped, 3)

    def test_a_purged_run_writes_no_rows_and_is_not_an_error(self):
        self.add_history()
        run_id = self.add_run()
        self.add_job(run_id, 2, None)

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(report["rows"], [])

    def test_the_candidates_carry_the_row_data_the_rules_need(self):
        run_id = self.add_run()
        self.add_job(run_id, 7, [output_row(7, expert=MAIN_EXPERT, case_name="Example Case",
                                            fit="possible_fit", confidence="91")],
                     input_row_value=input_row(7, filed="2025-05-06"))

        candidates, _, error = load_candidates(self.pool, run_id, MAIN_EXPERT, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(candidates, [{
            "run": run_id,
            "row": 7,
            "expert": MAIN_EXPERT,
            "retainer": "unknown",
            "email": "ada@example.com",
            "case_name": "Example Case",
            "fit_value": "possible_fit",
            "confidence": "91",
            "filed": "2025-05-06",
        }])

    def test_a_run_with_a_row_level_error_still_checks_its_good_rows(self):
        self.add_history()
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, email="bob@example.com")])
        self.add_job(run_id, 3, [output_row(3, extract_error="parse: no JSON")])

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(report["rows"][0]["email"], "bob@example.com")
        self.assertEqual(report["skipped_failed"], 1)

    def test_a_suffixed_case_name_is_found_for_the_duplicate_check(self):
        self.add_campaign(1)
        self.add_lead("ada@example.com")
        self.add_email("s1", "ada@example.com", subject="Example Case Name")
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, case_name="",
                                            case_name_short_ariel="Example Case Name")])
        self.add_job(run_id, 3, [output_row(3, case_name="Ordinary Case Name")])

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(report["rows"][0]["case_name"], "Example Case Name")
        self.assertEqual(report["rows"][0]["reason"], "already emailed about this case")
        self.assertEqual(report["rows"][1]["reason"], "may be emailed")

    def test_the_suffixed_case_name_fallback_is_the_first_key_in_order(self):
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, case_name="",
                                            case_name_short_z="Zeta Case Name",
                                            case_name_short_a="Alpha Case Name")])

        candidates, _, error = load_candidates(self.pool, run_id, MAIN_EXPERT, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(candidates[0]["case_name"], "Alpha Case Name")

    def test_the_check_time_is_used_for_the_days_since_the_last_email(self):
        self.add_campaign(1)
        self.add_lead("ada@example.com")
        self.add_email("s1", "ada@example.com", sent_time=CHECK_TIME - timedelta(days=3))
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2)])

        report, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(report["rows"][0]["reason"], "emailed 3 days ago")

    def test_a_successful_check_leaves_every_row_as_it_was(self):
        self.add_history()
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2)])
        before = self.snapshot()

        _, error = check_run(self.pool, run_id, CHECK_TIME, RULES, {})

        self.assertIsNone(error)
        self.assertEqual(self.snapshot(), before)

    def snapshot(self) -> dict:
        with self.pool.connection() as conn:
            return {
                "runs": conn.execute("SELECT * FROM runs ORDER BY id").fetchall(),
                "jobs": conn.execute(
                    "SELECT id, run_id, row_index, status, output_rows, error FROM jobs "
                    "ORDER BY id").fetchall(),
                "campaigns": conn.execute(
                    "SELECT * FROM smartlead_campaigns ORDER BY id").fetchall(),
                "leads": conn.execute("SELECT * FROM smartlead_leads ORDER BY map_id").fetchall(),
                "emails": conn.execute(
                    "SELECT * FROM smartlead_emails ORDER BY stats_id").fetchall(),
            }

    def test_run_row_is_read_as_it_is(self):
        run_id = self.add_run(expert="match")

        run, error = load_run(self.pool, run_id)

        self.assertIsNone(error)
        self.assertEqual(run["expert"], "match")
        self.assertEqual(run["status"], "finished")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRetainers(GateDatabaseTest):

    def test_load_retainers_yes_no_gone_and_unlinked(self):
        self.add_contact(1, active_retainer=True)
        self.add_contact(2, active_retainer=False)
        self.add_contact(3, active_retainer=True, gone=True)
        self.add_link("expert_yes", 1)
        self.add_link("expert_no", 2)
        self.add_link("expert_gone", 3)
        self.add_link("expert_missing", 999)

        retainers, error = load_retainers(self.pool)

        self.assertIsNone(error)
        self.assertEqual(retainers, {
            "expert_yes": True,
            "expert_no": False,
            "expert_gone": False,
            "expert_missing": False,
        })
        self.assertNotIn("expert_unlinked", retainers)

    def test_two_experts_linked_to_one_contact_share_its_retainer_mark(self):
        self.add_contact(1, active_retainer=True)
        self.add_link("expert_one", 1)
        self.add_link("expert_two", 1)

        retainers, error = load_retainers(self.pool)

        self.assertIsNone(error)
        self.assertEqual(retainers, {"expert_one": True, "expert_two": True})

    def test_candidates_carry_their_run_and_retainer(self):
        self.add_contact(1, active_retainer=True)
        self.add_link(MAIN_EXPERT, 1)
        run_id = self.add_run()
        self.add_job(run_id, 2, [output_row(2, expert=MAIN_EXPERT)])
        self.add_job(run_id, 3, [output_row(3, expert="expert_b")])

        candidates, _, error = load_candidates(
            self.pool, run_id, MAIN_EXPERT, RULES, {MAIN_EXPERT: True})

        self.assertIsNone(error)
        self.assertEqual([(row["run"], row["expert"], row["retainer"]) for row in candidates],
                         [(run_id, MAIN_EXPERT, "yes"), (run_id, "expert_b", "unknown")])

    def test_a_database_error_holds_no_values(self):
        self.add_contact(1, active_retainer=True)
        self.add_link("expert_secret", 1)

        with patch("enrichment.gate_store.guard",
                   side_effect=psycopg.OperationalError("expert_secret@example.com")):
            retainers, error = load_retainers(self.pool)

        self.assertIsNone(retainers)
        self.assertEqual(error, "db: read retainers: OperationalError")
        self.assertNotIn("expert_secret", error)


if __name__ == "__main__":
    unittest.main()
