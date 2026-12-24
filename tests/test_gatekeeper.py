import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from enrichment.config import HELD_EXPERT_NAMES, HELD_EXPERTS, PROMPTS_DIR
from enrichment.gatekeeper import as_datetime, evaluate, retainer_status

CHECK_TIME = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)

RULES = {
    "default": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
    "nurse": {"field": "expert_fit", "values": ["high", "medium"]},
    "status": {"field": "case_status", "values": ["qualified", "requires_manual_review"]},
    "all": {"all_named": True},
}

MAIN_EXPERT = "expert_a"
SUB_EXPERT = "medilex_medical"
OTHER_EXPERT = "expert_b"
HELD_EXPERT = "expert_held"


def email_row(world="MAIN", campaign_id=7, sent_time=CHECK_TIME - 30 * DAY, **overrides):
    row = {
        "world": world,
        "campaign_id": campaign_id,
        "lead_category": None,
        "subject": "",
        "body": "",
        "sent_time": sent_time,
        "is_unsubscribed": False,
        "is_bounced": False,
        "sender_bounce": False,
    }
    row.update(overrides)
    return row


def lead_row(world="MAIN", status="ACTIVE", category=None, is_unsubscribed=False,
             custom_fields=None, **overrides):
    row = {
        "world": world,
        "status": status,
        "category": category,
        "is_unsubscribed": is_unsubscribed,
        "custom_fields": custom_fields if custom_fields is not None else {},
    }
    row.update(overrides)
    return row


def history(leads=None, emails=None):
    return {"leads": list(leads or []), "emails": list(emails or [])}


def candidate(row=2, expert=MAIN_EXPERT, email="ada@example.com",
              case_name="Example Case Name", fit_value="strong_fit",
              confidence="80", filed="2026-01-01", **overrides):
    value = {
        "row": row,
        "expert": expert,
        "email": email,
        "case_name": case_name,
        "fit_value": fit_value,
        "confidence": confidence,
        "filed": filed,
    }
    value.update(overrides)
    return value


def run(candidates, histories=None, rules=None, campaign_experts=None,
        check_time=CHECK_TIME, min_days=None, block_not_interested=None, held_experts=None):
    histories = histories or {}
    filled = {}
    for item in candidates:
        key = str(item.get("email") or "").strip().lower()
        if key not in histories:
            filled[key] = history()
    filled.update(histories)
    settings = {}
    if min_days is not None:
        settings["min_days"] = min_days
    if block_not_interested is not None:
        settings["block_not_interested"] = block_not_interested
    if held_experts is not None:
        settings["held_experts"] = held_experts
    return evaluate(candidates, filled, check_time, rules or RULES,
                    campaign_experts or {}, **settings)


def only(result):
    assert len(result) == 1, result
    return result[0]


class TestTheReasonOrder(unittest.TestCase):

    def test_no_email_comes_before_the_fit_and_history_rules(self):
        result = only(run([candidate(email="", fit_value="not_fit")],
                          {"": history(emails=[email_row(is_unsubscribed=True)])}))

        self.assertEqual(result["reason"], "no email")

    def test_no_fit_comes_before_a_later_rule(self):
        result = only(run(
            [candidate(fit_value="not_fit", email="ada@example.com")],
            {"ada@example.com": history(emails=[email_row(is_bounced=True)])},
        ))

        self.assertEqual(result["reason"], "no fit")

    def test_every_pair_of_neighbouring_rules_in_their_order(self):
        cases = [
            ("no email", "no fit", candidate(email="", fit_value="not_fit"), history()),
            ("no fit", "bounced", candidate(fit_value="not_fit"),
             history(emails=[email_row(is_bounced=True)])),
            ("bounced", "unsubscribed",
             candidate(), history(emails=[email_row(is_bounced=True, is_unsubscribed=True)])),
            ("unsubscribed", "blocked", candidate(),
             history(leads=[lead_row(status="BLOCKED", is_unsubscribed=True)])),
            ("blocked", "do not contact", candidate(),
             history(leads=[lead_row(status="BLOCKED", category="Do Not Contact")])),
            ("do not contact", "wrong person", candidate(),
             history(leads=[lead_row(category="do not contact")])),
            ("wrong person", "pro se", candidate(),
             history(leads=[lead_row(category="wrong person"), lead_row(category="pro se")])),
            ("no fit", "expert on hold", candidate(fit_value="not_fit", expert=HELD_EXPERT),
             history()),
            ("expert on hold", "bounced", candidate(expert=HELD_EXPERT),
             history(emails=[email_row(is_bounced=True)])),
            ("pro se", "not interested", candidate(),
             history(leads=[lead_row(category="pro se"), lead_row(category="Not Interested")])),
            ("not interested", "emailed 1 days ago", candidate(),
             history(leads=[lead_row(category="Not Interested")],
                     emails=[email_row(sent_time=CHECK_TIME - DAY)])),
            ("emailed 1 days ago", "already emailed about this case", candidate(),
             history(emails=[email_row(sent_time=CHECK_TIME - DAY,
                                       subject="Example Case Name")])),
            ("already emailed about this case", "older case", candidate(filed="2026-01-01"),
             history(emails=[email_row(sent_time=CHECK_TIME - 30 * DAY,
                                       subject="Example Case Name")])),
            ("older case", "better case in this list", None, None),
            ("better case in this list", "may be emailed", None, None),
        ]
        for expected, also_present, item, past in cases:
            if item is None:
                continue
            with self.subTest(expected=expected, also_present=also_present):
                result = only(run([item], {"ada@example.com": past},
                                  campaign_experts={"7": MAIN_EXPERT},
                                  block_not_interested=True, held_experts=(HELD_EXPERT,)))
                self.assertEqual(result["reason"], expected)

    def test_older_case_comes_before_the_better_case_in_this_list(self):
        older = candidate(row=2, filed="2026-01-01", confidence="99")
        better = candidate(row=3, filed="2026-10-02", confidence="50")
        histories = {"ada@example.com": history(emails=[
            email_row(campaign_id=7, sent_time=datetime(2026, 10, 1, tzinfo=UTC)),
        ])}

        result = run([older, better], histories, campaign_experts={"7": MAIN_EXPERT})

        self.assertEqual(result[0]["reason"], "older case")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_the_better_case_in_this_list_comes_before_may_be_emailed(self):
        first = candidate(row=2, confidence="90")
        second = candidate(row=3, confidence="50")

        result = run([first, second])

        self.assertEqual([row["reason"] for row in result],
                         ["may be emailed", "better case in this list"])


class TestNoEmailBadEmailAndGenericInboxAreNotes(unittest.TestCase):

    def test_no_email_is_a_reason(self):
        result = only(run([candidate(email="", case_name="")]))

        self.assertEqual(result["reason"], "no email")
        self.assertIn("no email", result["notes"])

    def test_a_bad_email_is_a_reason(self):
        result = only(run([candidate(email="not an address")]))

        self.assertEqual(result["reason"], "bad email")
        self.assertIn("bad email", result["notes"])

    def test_a_bad_email_comes_before_a_block_sign(self):
        result = only(run([candidate(email="not an address")],
                          {"not an address": history(emails=[email_row(is_unsubscribed=True)])}))

        self.assertEqual(result["reason"], "bad email")

    def test_a_generic_inbox_is_a_note_and_not_a_reason(self):
        result = only(run([candidate(email="Info@Example.com")]))

        self.assertEqual(result["reason"], "may be emailed")
        self.assertIn("generic inbox", result["notes"])
        self.assertEqual(result["email"], "info@example.com")

    def test_a_normal_address_has_none_of_the_three_email_notes(self):
        result = only(run([candidate()]))

        for note in ("no email", "bad email", "generic inbox"):
            self.assertNotIn(note, result["notes"])


class TestNoFit(unittest.TestCase):

    def test_a_fit_value_outside_the_experts_rule_is_no_fit(self):
        result = only(run([candidate(fit_value="not_fit")]))
        self.assertEqual(result["reason"], "no fit")

    def test_a_missing_fit_field_is_no_fit(self):
        result = only(run([candidate(fit_value=None)]))
        self.assertEqual(result["reason"], "no fit")

    def test_each_expert_uses_its_own_fit_words(self):
        result = run([
            candidate(row=2, expert="nurse", email="one@example.com", fit_value="high"),
            candidate(row=3, expert="nurse", email="two@example.com", fit_value="strong_fit"),
            candidate(row=4, expert="status", email="three@example.com",
                      fit_value="requires_manual_review"),
        ])

        self.assertEqual(result[0]["reason"], "may be emailed")
        self.assertEqual(result[1]["reason"], "no fit")
        self.assertEqual(result[2]["reason"], "may be emailed")

    def test_all_named_counts_every_case(self):
        result = only(run([candidate(expert="all", fit_value=None)]))

        self.assertEqual(result["reason"], "may be emailed")
        self.assertEqual(result["fit"], "all named")

    def test_fit_values_are_compared_trimmed_and_in_lower_case(self):
        result = only(run([candidate(fit_value="  STRONG_FIT ")]))

        self.assertEqual(result["reason"], "may be emailed")


class TestBlockSigns(unittest.TestCase):

    def test_a_recipient_bounce_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(is_bounced=True, sender_bounce=False)])}))
        self.assertEqual(result["reason"], "bounced")

    def test_our_own_sender_bounce_does_not_block(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(is_bounced=True, sender_bounce=True)])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_an_unsubscribed_email_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(is_unsubscribed=True)])}))
        self.assertEqual(result["reason"], "unsubscribed")

    def test_an_unsubscribed_lead_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(is_unsubscribed=True)])}))
        self.assertEqual(result["reason"], "unsubscribed")

    def test_a_blocked_lead_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(status=" blocked ")])}))
        self.assertEqual(result["reason"], "blocked")

    def test_the_three_category_signs_block(self):
        for category, reason in (("Do Not Contact", "do not contact"),
                                 ("wrong person", "wrong person"),
                                 ("  PRO SE ", "pro se")):
            with self.subTest(category=category):
                result = only(run([candidate()], {"ada@example.com": history(
                    leads=[lead_row(category=category)])}))
                self.assertEqual(result["reason"], reason)

    def test_an_email_category_blocks_too(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(lead_category="Wrong Person")])}))
        self.assertEqual(result["reason"], "wrong person")

    def test_not_interested_blocks_while_the_switch_is_on(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(category="NOT INTERESTED")])}, block_not_interested=True))
        self.assertEqual(result["reason"], "not interested")

    def test_not_interested_does_not_block_by_default(self):
        # Client decision 2026-12-08: a lawyer who answered Not Interested may be emailed again
        # about a new case.
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(category="Not Interested")])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_the_not_interested_switch_can_be_turned_off(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(category="Not Interested")])}, block_not_interested=False))
        self.assertEqual(result["reason"], "may be emailed")

    def test_a_sign_older_than_everything_else_still_counts(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - 900 * DAY,
                              is_unsubscribed=True)])}))
        self.assertEqual(result["reason"], "unsubscribed")

    def test_none_in_every_optional_column_does_not_break_a_rule(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(status=None, category=None, is_unsubscribed=None,
                            custom_fields=None)],
            emails=[email_row(lead_category=None, subject=None, body=None,
                              sent_time=None, is_unsubscribed=None, is_bounced=None,
                              sender_bounce=None)])}))
        self.assertEqual(result["reason"], "may be emailed")


class TestTheFourWorldCombinations(unittest.TestCase):
    """A sign in the candidate's world blocks; a sign in the other world does not, except the two
    MAIN signs a SUB candidate must always honour."""

    def decide(self, candidate_expert, row_world, **row):
        return only(run([candidate(expert=candidate_expert)],
                        {"ada@example.com": history(emails=[email_row(world=row_world, **row)])}))

    def test_bounced(self):
        self.assertEqual(self.decide(MAIN_EXPERT, "MAIN", is_bounced=True)["reason"], "bounced")
        self.assertEqual(self.decide(MAIN_EXPERT, "SUB", is_bounced=True)["reason"],
                         "may be emailed")
        self.assertEqual(self.decide(SUB_EXPERT, "SUB", is_bounced=True)["reason"], "bounced")
        self.assertEqual(self.decide(SUB_EXPERT, "MAIN", is_bounced=True)["reason"],
                         "may be emailed")

    def test_unsubscribed(self):
        self.assertEqual(self.decide(MAIN_EXPERT, "MAIN", is_unsubscribed=True)["reason"],
                         "unsubscribed")
        self.assertEqual(self.decide(MAIN_EXPERT, "SUB", is_unsubscribed=True)["reason"],
                         "may be emailed")
        self.assertEqual(self.decide(SUB_EXPERT, "SUB", is_unsubscribed=True)["reason"],
                         "unsubscribed")
        self.assertEqual(self.decide(SUB_EXPERT, "MAIN", is_unsubscribed=True)["reason"],
                         "unsubscribed")

    def test_blocked_lead(self):
        for candidate_expert, row_world, expected in (
                (MAIN_EXPERT, "MAIN", "blocked"),
                (MAIN_EXPERT, "SUB", "may be emailed"),
                (SUB_EXPERT, "SUB", "blocked"),
                (SUB_EXPERT, "MAIN", "blocked"),
        ):
            with self.subTest(expert=candidate_expert, world=row_world):
                result = only(run([candidate(expert=candidate_expert)], {
                    "ada@example.com": history(leads=[lead_row(world=row_world, status="BLOCKED")])
                }))
                self.assertEqual(result["reason"], expected)

    def test_category_signs(self):
        for category, reason in (("Do Not Contact", "do not contact"),
                                 ("Wrong Person", "wrong person"),
                                 ("Pro Se", "pro se"),
                                 ("Not Interested", "not interested")):
            for candidate_expert, row_world, expected in (
                    (MAIN_EXPERT, "MAIN", reason),
                    (MAIN_EXPERT, "SUB", "may be emailed"),
                    (SUB_EXPERT, "SUB", reason),
                    (SUB_EXPERT, "MAIN", "may be emailed"),
            ):
                with self.subTest(category=category, expert=candidate_expert, world=row_world):
                    result = only(run([candidate(expert=candidate_expert)], {
                        "ada@example.com": history(leads=[lead_row(world=row_world,
                                                                  category=category)])
                    }, block_not_interested=True))
                    self.assertEqual(result["reason"], expected)

    def test_a_lead_that_is_gone_while_its_emails_stay(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(world="MAIN", is_unsubscribed=True)])}))
        self.assertEqual(result["reason"], "unsubscribed")

    def test_a_missing_campaign_is_read_as_main(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(world="MAIN", campaign_id=None, is_unsubscribed=True)])}))
        self.assertEqual(result["reason"], "unsubscribed")


class TestDaysBetweenEmails(unittest.TestCase):

    def test_exactly_14_days_is_allowed(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - 14 * DAY)])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_one_second_less_than_14_days_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - 14 * DAY + timedelta(seconds=1))])}))
        self.assertEqual(result["reason"], "emailed 13 days ago")

    def test_another_time_zone_is_the_same_instant(self):
        plus_five = timezone(timedelta(hours=5))
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - 20 * DAY)])}))
        other = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=(CHECK_TIME - 20 * DAY).astimezone(plus_five))])}))

        self.assertEqual(result["reason"], other["reason"])
        self.assertEqual(other["reason"], "may be emailed")

    def test_a_sender_bounce_never_counts_as_an_email(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - DAY, is_bounced=True,
                              sender_bounce=True),
                    email_row(sent_time=CHECK_TIME - 40 * DAY)])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_the_last_email_is_for_this_address_in_this_world_only(self):
        histories = {
            "ada@example.com": history(emails=[
                email_row(world="SUB", sent_time=CHECK_TIME - DAY),
                email_row(world="MAIN", sent_time=CHECK_TIME - 40 * DAY),
            ]),
            "bob@example.com": history(emails=[email_row(sent_time=CHECK_TIME - DAY)]),
        }
        result = only(run([candidate()], histories))

        self.assertEqual(result["reason"], "may be emailed")
        self.assertEqual(result["last_email"], (CHECK_TIME - 40 * DAY).date().isoformat())

    def test_the_report_names_the_days_since_the_last_email(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=CHECK_TIME - 3 * DAY)])}))

        self.assertEqual(result["reason"], "emailed 3 days ago")
        self.assertEqual(result["last_email"], (CHECK_TIME - 3 * DAY).date().isoformat())

    def test_an_email_without_a_sent_time_cannot_count(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(sent_time=None)])}))
        self.assertEqual(result["reason"], "may be emailed")


class TestAlreadyEmailedAboutThisCase(unittest.TestCase):

    def test_the_case_name_in_an_email_subject_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(subject="Re: Example Case Name, today")])}))
        self.assertEqual(result["reason"], "already emailed about this case")

    def test_the_case_name_in_an_email_body_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(body="<p>About example   CASE name</p>")])}))
        self.assertEqual(result["reason"], "already emailed about this case")

    def test_the_case_name_in_the_lead_custom_fields_blocks(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(custom_fields={"note": "Example Case Name"})])}))
        self.assertEqual(result["reason"], "already emailed about this case")

    def test_a_name_of_seven_characters_is_not_compared(self):
        result = only(run([candidate(case_name="Seven77")], {"ada@example.com": history(
            emails=[email_row(subject="Seven77")])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_a_name_of_eight_characters_is_compared(self):
        result = only(run([candidate(case_name="Eight888")], {"ada@example.com": history(
            emails=[email_row(subject="eight888")])}))
        self.assertEqual(result["reason"], "already emailed about this case")

    def test_regular_expression_characters_are_matched_literally(self):
        result = only(run([candidate(case_name="Smith (v.) Jones?")],
                          {"ada@example.com": history(
                              emails=[email_row(subject="smith (V.) jones?")])}))
        self.assertEqual(result["reason"], "already emailed about this case")

    def test_the_same_name_with_different_regex_characters_does_not_match(self):
        result = only(run([candidate(case_name="Smith (v.) Jones?")],
                          {"ada@example.com": history(
                              emails=[email_row(subject="smith v. jones")])}))
        self.assertEqual(result["reason"], "may be emailed")

    def test_a_name_in_another_addresses_email_does_not_block(self):
        histories = {
            "ada@example.com": history(),
            "bob@example.com": history(emails=[email_row(subject="Example Case Name")]),
        }
        result = only(run([candidate()], histories))
        self.assertEqual(result["reason"], "may be emailed")


class TestOlderCase(unittest.TestCase):

    def test_a_case_filed_on_the_last_email_day_is_older(self):
        result = only(run(
            [candidate(filed="2026-10-01")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, 14, 0, tzinfo=UTC))])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "older case")

    def test_a_case_filed_after_the_last_email_is_allowed(self):
        result = only(run(
            [candidate(filed="2026-10-02")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, 14, 0, tzinfo=UTC))])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "may be emailed")

    def test_another_experts_email_does_not_make_this_case_older(self):
        result = only(run(
            [candidate(filed="2026-10-02")],
            {"ada@example.com": history(emails=[
                email_row(campaign_id=8, sent_time=datetime(2026, 10, 1, tzinfo=UTC))])},
            campaign_experts={"8": OTHER_EXPERT},
        ))
        self.assertEqual(result["reason"], "may be emailed")

    def test_a_campaign_without_an_expert_entry_is_noted(self):
        result = only(run(
            [candidate(filed="2026-10-02")],
            {"ada@example.com": history(emails=[
                email_row(campaign_id=8, sent_time=datetime(2026, 10, 1, tzinfo=UTC))])},
            campaign_experts={},
        ))
        self.assertEqual(result["reason"], "may be emailed")
        self.assertIn("campaign unknown", result["notes"])

    def test_a_missing_filing_date_is_noted_and_is_not_a_reason(self):
        result = only(run(
            [candidate(filed="")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, tzinfo=UTC))])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "may be emailed")
        self.assertIn("no filing date", result["notes"])

    def test_an_unreadable_filing_date_is_noted_and_is_not_a_reason(self):
        result = only(run(
            [candidate(filed="sometime last spring")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, tzinfo=UTC))])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "may be emailed")
        self.assertIn("no filing date", result["notes"])

    def test_a_short_american_filing_date_is_read(self):
        result = only(run(
            [candidate(filed="9/15/2026")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, tzinfo=UTC))])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "older case")

    def test_an_email_that_only_bounced_on_our_side_is_no_last_email(self):
        result = only(run(
            [candidate(filed="2026-10-02")],
            {"ada@example.com": history(emails=[
                email_row(sent_time=datetime(2026, 10, 1, tzinfo=UTC),
                          is_bounced=True, sender_bounce=True)])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "may be emailed")

    def test_the_report_shows_the_last_email_for_the_expert(self):
        expert_email = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
        result = only(run(
            [candidate(filed="2026-09-01")],
            {"ada@example.com": history(emails=[email_row(sent_time=expert_email)])},
            campaign_experts={"7": MAIN_EXPERT},
        ))
        self.assertEqual(result["reason"], "older case")
        self.assertEqual(result["last_email"], "2026-10-01")


class TestBetterCaseInThisList(unittest.TestCase):

    def test_strong_before_possible(self):
        result = run([
            candidate(row=2, fit_value="possible_fit", confidence="99"),
            candidate(row=3, fit_value="strong_fit", confidence="1"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_the_higher_confidence_wins_with_the_same_fit(self):
        result = run([candidate(row=2, confidence="90"), candidate(row=3, confidence="91")])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_the_newer_filing_date_wins_with_the_same_confidence(self):
        result = run([candidate(row=2, filed="2026-01-01"),
                      candidate(row=3, filed="2026-02-01")])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_the_lower_row_number_wins_with_everything_else_equal(self):
        result = run([candidate(row=9), candidate(row=4)])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_all_named_comes_last(self):
        result = run([
            candidate(row=2, expert="all", fit_value=None),
            candidate(row=3, fit_value="possible_fit"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_two_equal_fits_use_their_own_words_order(self):
        result = run([
            candidate(row=2, expert="nurse", fit_value="medium", confidence="99"),
            candidate(row=3, expert="nurse", fit_value="high", confidence="1"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_a_full_tie_still_has_one_winner(self):
        first = run([candidate(row=2, expert="expert_b"), candidate(row=2, expert="expert_a")])
        second = run([candidate(row=2, expert="expert_a"), candidate(row=2, expert="expert_b")])

        winners = [row["expert"] for row in first if row["reason"] == "may be emailed"]
        again = [row["expert"] for row in second if row["reason"] == "may be emailed"]
        self.assertEqual(winners, ["expert_a"])
        self.assertEqual(again, ["expert_a"])

    def test_the_same_address_in_two_worlds_gets_one_allowed_row_each(self):
        result = run([
            candidate(row=2, expert=SUB_EXPERT),
            candidate(row=3, expert=MAIN_EXPERT),
        ])

        self.assertEqual([row["reason"] for row in result], ["may be emailed", "may be emailed"])
        self.assertEqual([row["world"] for row in result], ["SUB", "MAIN"])

    def test_a_bad_email_is_not_grouped_with_another_bad_email(self):
        result = run([candidate(row=2, email="bad"), candidate(row=3, email="bad")])

        self.assertEqual([row["reason"] for row in result], ["bad email", "bad email"])

    def test_no_email_is_not_grouped_with_no_email(self):
        result = run([candidate(row=2, email=""), candidate(row=3, email="")])

        self.assertEqual([row["reason"] for row in result], ["no email", "no email"])

    def test_the_same_attorney_on_several_cases_experts_and_rows(self):
        result = run([
            candidate(row=2, expert="expert_a", fit_value="strong_fit", confidence="50",
                      case_name="Alpha Case Name"),
            candidate(row=3, expert="expert_b", fit_value="possible_fit", confidence="99",
                      case_name="Beta Case Name"),
            candidate(row=4, expert="medilex_medical", fit_value="possible_fit",
                      confidence="99", case_name="Gamma Case Name"),
        ])

        self.assertEqual(result[0]["reason"], "may be emailed")
        self.assertEqual(result[1]["reason"], "better case in this list")
        self.assertEqual(result[2]["reason"], "may be emailed")


class TestWarmColdNew(unittest.TestCase):

    def test_a_warm_category_in_the_same_world_is_warm(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(category="  inTereSTED ")])}))
        self.assertEqual(result["warm_cold_new"], "warm")

    def test_every_configured_warm_category_is_warm(self):
        for category in ("Information Request", "Meeting Request", "CV Requested",
                         "Call with Expert Requested", "Call with EWG Requested",
                         "Needs Expert For Another Case/Specialty", "Case Settled",
                         "Not for this case"):
            with self.subTest(category=category):
                result = only(run([candidate()], {"ada@example.com": history(
                    leads=[lead_row(category=category)])}))
                self.assertEqual(result["warm_cold_new"], "warm")

    def test_a_warm_category_on_an_email_is_warm(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(lead_category="Meeting Request")])}))
        self.assertEqual(result["warm_cold_new"], "warm")

    def test_a_warm_category_in_another_world_is_not_warm(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(world="SUB", category="Interested")])}))
        self.assertEqual(result["warm_cold_new"], "new")

    def test_a_plain_email_before_is_cold(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row()])}))
        self.assertEqual(result["warm_cold_new"], "cold")

    def test_a_lead_alone_is_new(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row()])}))
        self.assertEqual(result["warm_cold_new"], "new")

    def test_no_history_is_new(self):
        result = only(run([candidate()]))
        self.assertEqual(result["warm_cold_new"], "new")

    def test_an_email_that_only_bounced_on_our_side_is_new(self):
        result = only(run([candidate()], {"ada@example.com": history(
            emails=[email_row(is_bounced=True, sender_bounce=True)])}))
        self.assertEqual(result["warm_cold_new"], "new")

    def test_a_blocked_row_still_gets_its_temperature(self):
        result = only(run([candidate()], {"ada@example.com": history(
            leads=[lead_row(category="Interested", status="BLOCKED")])}))
        self.assertEqual(result["reason"], "blocked")
        self.assertEqual(result["warm_cold_new"], "warm")


class TestTheRetainerRule(unittest.TestCase):

    def test_retainer_status_is_yes_no_or_unknown(self):
        retainers = {"a_retainer": True, "a_plain": False}

        self.assertEqual(retainer_status("a_retainer", retainers), "yes")
        self.assertEqual(retainer_status("a_plain", retainers), "no")
        self.assertEqual(retainer_status("someone_else", retainers), "unknown")

    def test_a_retainer_case_wins_over_a_stronger_non_retainer_case(self):
        result = run([
            candidate(row=2, expert=MAIN_EXPERT, retainer="no", fit_value="strong_fit",
                      confidence="99"),
            candidate(row=3, expert=OTHER_EXPERT, retainer="yes", fit_value="possible_fit",
                      confidence="10"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_unknown_and_no_are_equal_and_fall_back_to_the_old_order(self):
        result = run([
            candidate(row=2, expert=MAIN_EXPERT, retainer="no", fit_value="possible_fit",
                      confidence="99"),
            candidate(row=3, expert=OTHER_EXPERT, retainer="unknown", fit_value="strong_fit",
                      confidence="1"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_two_retainer_cases_keep_the_old_order(self):
        result = run([
            candidate(row=2, expert=MAIN_EXPERT, retainer="yes", fit_value="possible_fit",
                      confidence="99"),
            candidate(row=3, expert=OTHER_EXPERT, retainer="yes", fit_value="strong_fit",
                      confidence="1"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_a_retainer_non_fit_never_wins(self):
        result = run([
            candidate(row=2, expert=MAIN_EXPERT, retainer="yes", fit_value="not_fit"),
            candidate(row=3, expert=OTHER_EXPERT, retainer="no", fit_value="strong_fit"),
        ])

        self.assertEqual(result[0]["reason"], "no fit")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_a_blocked_retainer_case_does_not_take_the_place(self):
        result = run(
            [
                candidate(row=2, expert=MAIN_EXPERT, retainer="yes", fit_value="possible_fit",
                          case_name="Example Case Name"),
                candidate(row=3, expert=OTHER_EXPERT, retainer="no", fit_value="strong_fit",
                          case_name="Different Case Name"),
            ],
            {"ada@example.com": history(emails=[
                email_row(sent_time=CHECK_TIME - 30 * DAY, subject="Example Case Name")])},
        )

        self.assertEqual(result[0]["reason"], "already emailed about this case")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_a_retainer_case_in_another_world_does_not_compete(self):
        result = run([
            candidate(row=2, expert=SUB_EXPERT, retainer="yes", fit_value="possible_fit"),
            candidate(row=3, expert=MAIN_EXPERT, retainer="no", fit_value="strong_fit"),
        ])

        self.assertEqual(result[0]["reason"], "may be emailed")
        self.assertEqual(result[1]["reason"], "may be emailed")

    def test_all_named_retainer_wins_over_non_retainer_strong_fit(self):
        result = run([
            candidate(row=2, expert="all", retainer="yes", fit_value=None),
            candidate(row=3, expert=MAIN_EXPERT, retainer="no", fit_value="strong_fit"),
        ])

        self.assertEqual(result[0]["reason"], "may be emailed")
        self.assertEqual(result[1]["reason"], "better case in this list")

    def test_a_candidate_without_a_retainer_key_counts_as_unknown(self):
        result = run([
            candidate(row=2, expert=MAIN_EXPERT, retainer="no", fit_value="possible_fit",
                      confidence="99"),
            candidate(row=3, expert=OTHER_EXPERT, fit_value="strong_fit", confidence="1"),
        ])

        self.assertEqual(result[0]["reason"], "better case in this list")
        self.assertEqual(result[1]["reason"], "may be emailed")
        self.assertEqual(result[1]["retainer"], "unknown")

    def test_the_report_rows_carry_run_and_retainer(self):
        result = only(run([candidate(run=7, retainer="yes")]))

        self.assertEqual(result["run"], 7)
        self.assertEqual(result["retainer"], "yes")

    def test_the_tie_break_after_filing_date_is_run_then_row(self):
        result = run([
            candidate(row=9, run=2),
            candidate(row=4, run=3),
        ])

        self.assertEqual(result[0]["reason"], "may be emailed")
        self.assertEqual(result[1]["reason"], "better case in this list")


class TestTheCheckTime(unittest.TestCase):

    def test_a_time_without_a_zone_is_read_as_utc(self):
        self.assertEqual(as_datetime("2026-12-01T09:00:00"), CHECK_TIME)

    def test_a_time_with_a_zone_keeps_its_instant(self):
        self.assertEqual(as_datetime("2026-12-01T14:00:00+05:00"), CHECK_TIME)


class TestTheReportFields(unittest.TestCase):

    def test_every_row_names_the_input_it_came_from(self):
        result = only(run([candidate(row=5, expert="nurse", email=" Bob@Example.com ",
                                     case_name="Example Case Name", fit_value="high",
                                     confidence="71")]))

        self.assertEqual(result["row"], 5)
        self.assertEqual(result["expert"], "nurse")
        self.assertEqual(result["email"], "bob@example.com")
        self.assertEqual(result["case_name"], "Example Case Name")
        self.assertEqual(result["fit"], "high")
        self.assertEqual(result["confidence"], "71")
        self.assertEqual(result["world"], "MAIN")
        self.assertEqual(result["warm_cold_new"], "new")
        self.assertEqual(result["last_email"], "")
        self.assertEqual(result["reason"], "may be emailed")

    def test_the_results_keep_the_candidate_order(self):
        result = run([candidate(row=9), candidate(row=3), candidate(row=6)])

        self.assertEqual([row["row"] for row in result], [9, 3, 6])


if __name__ == "__main__":
    unittest.main()


class TestExpertsWithoutAPrompt(unittest.TestCase):

    def test_the_row_says_that_the_fit_comes_from_the_match(self):
        rows = run([candidate(expert="Pat Example", no_prompt=True, confidence=71)])

        self.assertEqual(rows[0]["reason"], "may be emailed")
        self.assertIn("no prompt, fit from the match", rows[0]["notes"])

    def test_an_expert_with_a_prompt_has_no_such_note(self):
        rows = run([candidate()])

        self.assertNotIn("no prompt", rows[0]["notes"])

    def test_a_prompt_verdict_wins_over_a_surer_match_of_the_same_fit(self):
        rows = run([candidate(expert="Pat Example", no_prompt=True, confidence=99),
                      candidate(row=3, confidence="60")])

        self.assertEqual([row["reason"] for row in rows],
                         ["better case in this list", "may be emailed"])

    def test_a_strong_match_wins_over_a_possible_verdict(self):
        rows = run([candidate(fit_value="possible_fit", confidence="95"),
                      candidate(row=3, expert="Pat Example", no_prompt=True, confidence=60)])

        self.assertEqual([row["reason"] for row in rows],
                         ["better case in this list", "may be emailed"])

    def test_the_surer_match_wins_between_two_experts_without_a_prompt(self):
        rows = run([candidate(expert="Ada Example", no_prompt=True, confidence=61),
                      candidate(expert="Pat Example", no_prompt=True, confidence=88)])

        self.assertEqual([row["reason"] for row in rows],
                         ["better case in this list", "may be emailed"])


class TestHeldExperts(unittest.TestCase):
    """Experts the client holds back: their fitting cases are never emailed (client, 2026-12-13)."""

    def test_a_fitting_case_of_a_held_expert_is_on_hold(self):
        result = only(run([candidate(expert=HELD_EXPERT)], held_experts=(HELD_EXPERT,)))
        self.assertEqual(result["reason"], "expert on hold")

    def test_a_held_case_never_takes_the_address_from_another_expert(self):
        held = candidate(row=2, expert=HELD_EXPERT, fit_value="strong_fit", confidence="99")
        other = candidate(row=3, expert=OTHER_EXPERT, fit_value="possible_fit", confidence="40")
        reasons = [row["reason"] for row in run([held, other], held_experts=(HELD_EXPERT,))]
        self.assertEqual(reasons, ["expert on hold", "may be emailed"])

    def test_an_expert_not_on_the_list_is_not_held(self):
        result = only(run([candidate(expert=OTHER_EXPERT)], held_experts=(HELD_EXPERT,)))
        self.assertEqual(result["reason"], "may be emailed")

    def test_the_shipped_hold_list_holds_the_early_stage_experts(self):
        self.assertEqual(set(HELD_EXPERTS), {
            "doug_seeman_entomology",
            "rick_larkin_emergency_management",
            "simon_dardashti_pain_management",
            "tim_martin_mining_safety",
            "veronica_carullo_pediatric_anesthesiology",
        })

    def test_every_held_expert_is_a_prompt_key(self):
        for expert in HELD_EXPERTS:
            with self.subTest(expert=expert):
                self.assertTrue((Path(PROMPTS_DIR) / "experts" / f"{expert}.txt").is_file())

    def test_the_default_hold_list_is_used(self):
        result = only(run([candidate(expert="tim_martin_mining_safety")]))
        self.assertEqual(result["reason"], "expert on hold")

    def test_a_held_expert_is_held_under_the_hubspot_name_too(self):
        for name in HELD_EXPERT_NAMES:
            with self.subTest(name=name):
                result = only(run([candidate(expert=name, no_prompt=True)]))
                self.assertEqual(result["reason"], "expert on hold")

    def test_the_shipped_held_names_belong_to_held_experts(self):
        self.assertTrue(HELD_EXPERT_NAMES)
        for name in HELD_EXPERT_NAMES:
            with self.subTest(name=name):
                last = name.split()[-1].casefold()
                self.assertTrue([key for key in HELD_EXPERTS if last in key.split("_")])
