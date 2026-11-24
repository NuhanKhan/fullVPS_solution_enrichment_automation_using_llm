import json
import unittest
from types import SimpleNamespace

from enrichment.config import EXTRACT_MAX_TOKENS, EXTRACT_PROVIDER
from enrichment.extract import (
    build_extract_prompt,
    clean_attorneys,
    extract_case,
    pick_opener,
    validate_extract,
)


def attorney(first=None, last=None, email=None, phone=None, address=None):
    return {"first_name": first, "last_name": last, "email": email, "phone": phone, "address": address}


class TestPickOpener(unittest.TestCase):

    def test_even_rows_use_opener_two(self):
        self.assertEqual(pick_opener(2), 2)

    def test_odd_rows_use_opener_one(self):
        self.assertEqual(pick_opener(3), 1)


class TestBuildExtractPrompt(unittest.TestCase):

    def test_text_and_opener_are_filled_in(self):
        template = "Use opener number {{opener_number}}:\n{{pdf_text}}"
        result = build_extract_prompt(template, "COMPLAINT TEXT", 3)
        self.assertEqual(result, ("Use opener number 1:\nCOMPLAINT TEXT", None))

    def test_build_prompt_without_opener_placeholder_fills_only_pdf_text(self):
        # Many production prompts have no opener placeholder; passing an unused value is an error
        template = "Read the complaint:\n{{pdf_text}}"
        result = build_extract_prompt(template, "COMPLAINT TEXT", 2)
        self.assertEqual(result, ("Read the complaint:\nCOMPLAINT TEXT", None))

    def test_build_prompt_with_opener_placeholder_still_fills_the_opener(self):
        template = "Opener {{opener_number}}:\n{{pdf_text}}"
        result = build_extract_prompt(template, "COMPLAINT TEXT", 2)
        self.assertEqual(result, ("Opener 2:\nCOMPLAINT TEXT", None))

    def test_template_without_pdf_text_returns_error(self):
        result, error = build_extract_prompt("{{opener_number}}", "COMPLAINT TEXT", 2)
        self.assertIsNone(result)
        self.assertIsNotNone(error)


class TestCleanAttorneys(unittest.TestCase):

    def test_attorney_with_no_name_and_no_email_is_dropped(self):
        result = clean_attorneys([attorney(phone="555"), attorney(first="Ana", last="Ruiz")])
        self.assertEqual(result, [attorney(first="Ana", last="Ruiz")])

    def test_same_email_is_kept_once(self):
        result = clean_attorneys([
            attorney(first="Ana", email="ana@firm.com"),
            attorney(first="Ana", email=" ANA@firm.com "),
        ])
        self.assertEqual(result, [attorney(first="Ana", email="ana@firm.com")])

    def test_attorneys_without_email_are_all_kept(self):
        result = clean_attorneys([attorney(first="Ana"), attorney(first="Bo")])
        self.assertEqual(result, [attorney(first="Ana"), attorney(first="Bo")])

    def test_email_only_attorney_is_kept_without_a_name(self):
        result = clean_attorneys([attorney(email="info@firm.com")])
        self.assertEqual(result, [attorney(email="info@firm.com")])


class TestValidateExtract(unittest.TestCase):

    def good(self):
        return {
            "attorneys": [attorney(first="Ana", last="Ruiz", email="ana@firm.com")],
            "case_name_short": "Smith v Jones",
            "outreach_one_liner": "I came across Smith v Jones involving a fall.",
        }

    def test_good_reply_passes_with_clean_attorneys(self):
        data = self.good()
        data["attorneys"].append(attorney())
        result, error = validate_extract(data)
        self.assertIsNone(error)
        self.assertEqual(result["attorneys"], [attorney(first="Ana", last="Ruiz", email="ana@firm.com")])

    def test_input_dict_is_not_modified(self):
        data = self.good()
        data["attorneys"].append(attorney())
        validate_extract(data)
        self.assertEqual(len(data["attorneys"]), 2)

    def test_missing_attorneys_returns_error(self):
        data = self.good()
        del data["attorneys"]
        self.assertIsNotNone(validate_extract(data)[1])

    def test_attorneys_not_a_list_returns_error(self):
        data = self.good()
        data["attorneys"] = "Ana Ruiz"
        self.assertIsNotNone(validate_extract(data)[1])

    def test_attorney_not_an_object_returns_error(self):
        data = self.good()
        data["attorneys"] = ["Ana Ruiz"]
        self.assertIsNotNone(validate_extract(data)[1])

    def test_missing_attorneys_names_the_keys(self):
        data = {"summary": "A fall.", "claim_amount": None, "expert_fit": "strong_fit"}

        result, error = validate_extract(data)

        self.assertIsNone(result)
        self.assertEqual(error, "attorneys is missing or not a list (keys: claim_amount, expert_fit, summary)")

    def test_odd_keys_are_left_out_of_the_hint(self):
        long_key = "k" * 40
        data = {"Ana Ruiz": 1, "a-b": 2, "ok_key": 3, long_key: 4}

        _, error = validate_extract(data)

        self.assertIn("ok_key", error)
        self.assertIn("k" * 30, error)
        self.assertNotIn("k" * 31, error)
        self.assertNotIn("Ana", error)
        self.assertNotIn("a-b", error)

    def test_reply_without_keys_says_no_keys(self):
        _, error = validate_extract({})
        self.assertEqual(error, "attorneys is missing or not a list (no keys)")

    def test_good_reply_has_no_warning(self):
        result, error = validate_extract(self.good())
        self.assertIsNone(error)
        self.assertIsNone(result["extract_warning"])

    def test_blank_outreach_one_liner_keeps_the_data_with_a_warning(self):
        # Real case: ER sheet row 4 came back with an empty one-liner, a paid extraction was thrown away
        data = self.good()
        data["outreach_one_liner"] = "  "
        result, error = validate_extract(data)
        self.assertIsNone(error)
        self.assertEqual(result["case_name_short"], "Smith v Jones")
        self.assertIn("outreach_one_liner", result["extract_warning"])

    def test_null_outreach_one_liner_keeps_the_data_with_a_warning(self):
        data = self.good()
        data["outreach_one_liner"] = None
        result, error = validate_extract(data)
        self.assertIsNone(error)
        self.assertIsNotNone(result["extract_warning"])

    def test_unfilled_case_name_placeholder_keeps_the_data_with_a_warning(self):
        data = self.good()
        data["outreach_one_liner"] = "I came across [CASE_NAME] involving a fall."
        result, error = validate_extract(data)
        self.assertIsNone(error)
        self.assertIn("[CASE_NAME]", result["extract_warning"])


class FakeCompletions:

    def __init__(self, reply: dict):
        self.reply = reply
        self.requests = []

    def create(self, **kwargs) -> SimpleNamespace:
        self.requests.append(kwargs)
        usage = SimpleNamespace(cost=0.01, prompt_tokens=1200, completion_tokens=300,
                                completion_tokens_details=SimpleNamespace(reasoning_tokens=40))
        message = SimpleNamespace(content=json.dumps(self.reply))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage,
                               provider="CoreWeave")


class FakeClient:

    def __init__(self, reply: dict):
        self.completions = FakeCompletions(reply)
        self.chat = SimpleNamespace(completions=self.completions)


class TestExtractCase(unittest.TestCase):

    def test_extract_uses_the_extract_rules(self):
        client = FakeClient({"attorneys": [], "outreach_one_liner": "An opening line."})

        extract, cost, meta, error = extract_case(client, "{{pdf_text}}", "COMPLAINT TEXT", 2)

        self.assertIsNone(error)
        self.assertEqual(extract["attorneys"], [])
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(meta["provider"], "CoreWeave")
        self.assertEqual(meta["tokens_in"], 1200)
        self.assertEqual(client.completions.requests[0]["extra_body"], {"provider": EXTRACT_PROVIDER})

    def test_extract_sends_the_limit(self):
        client = FakeClient({"attorneys": [], "outreach_one_liner": "An opening line."})

        extract_case(client, "Read:\n{{pdf_text}}", "COMPLAINT TEXT", 2)

        self.assertEqual(client.completions.requests[0]["max_tokens"], EXTRACT_MAX_TOKENS)

    def test_answer_without_fit_is_an_error_with_its_cost(self):
        client = FakeClient({"attorneys": [], "outreach_one_liner": "An opening line."})

        extract, cost, meta, error = extract_case(client, "{{pdf_text}}", "COMPLAINT TEXT", 2,
                                                  fit_field="expert_fit")

        self.assertIsNone(extract)
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(meta["provider"], "CoreWeave")
        self.assertEqual(error, "validate: expert_fit is missing")

    def test_answer_with_a_fit_passes(self):
        client = FakeClient({"attorneys": [], "expert_fit": "not_fit",
                             "outreach_one_liner": "An opening line."})

        extract, cost, _, error = extract_case(client, "{{pdf_text}}", "COMPLAINT TEXT", 2,
                                               fit_field="expert_fit")

        self.assertIsNone(error)
        self.assertEqual(extract["expert_fit"], "not_fit")
        self.assertAlmostEqual(cost, 0.01)

    def test_expert_without_fit_field_is_unchanged(self):
        client = FakeClient({"attorneys": [], "outreach_one_liner": "An opening line."})

        extract, _, _, error = extract_case(client, "{{pdf_text}}", "COMPLAINT TEXT", 2,
                                            fit_field=None)

        self.assertIsNone(error)
        self.assertEqual(extract["attorneys"], [])

    def test_morhaim_status_is_required(self):
        client = FakeClient({"attorneys": [], "expert_fit": "not_fit",
                             "outreach_one_liner": "An opening line."})

        extract, cost, _, error = extract_case(client, "{{pdf_text}}", "COMPLAINT TEXT", 2,
                                               fit_field="morhaim_status")

        self.assertIsNone(extract)
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(error, "validate: morhaim_status is missing")
