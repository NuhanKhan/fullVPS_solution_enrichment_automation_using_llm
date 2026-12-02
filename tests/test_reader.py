import copy
import json
import unittest
from types import SimpleNamespace

from enrichment.config import (
    EXTRACT_PROVIDER,
    READER_MAX_TOKENS,
    READER_MODEL,
    READER_SUMMARY_MIN_CHARS,
)
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.reader import (
    ATTORNEY_KEYS,
    READING_KEYS,
    build_reader_prompt,
    load_reader_prompt,
    read_case,
    reader_version,
    validate_reading,
)

SUMMARY = (
    "The plaintiff sues a hospital and two doctors over care given in an emergency "
    "department. According to the complaint the patient arrived with chest pain and was "
    "sent home after a short examination. The next day the patient returned in cardiac "
    "arrest and could not be revived. The complaint says the first visit missed the signs "
    "of a heart attack and that the discharge was premature. It asks for damages for the "
    "patient's death and for the family's loss. The claims are medical negligence and "
    "wrongful death."
)

JSON_MARKER = "Return EXACTLY this JSON structure:"


def attorney(first=None, last=None, email=None, side=None, firm=None):
    return {
        "first_name": first,
        "last_name": last,
        "email": email,
        "phone": None,
        "address": None,
        "firm": firm,
        "side": side,
    }


def reading_reply(**overrides) -> dict:
    reply = {
        "case_name_short": "Parker v Mercy Hospital",
        "court": "Superior Court of California",
        "state": "CA",
        "date_filed": "2025-03-04",
        "plaintiffs": ["Jordan Parker"],
        "defendants": ["Mercy Hospital", "Ana Ruiz"],
        "attorneys": [attorney(first="Ana", last="Ruiz", email="ana@example-firm.test", side="defendant")],
        "plaintiff_firm": "Parker Law Group",
        "claim_amount": None,
        "claims": ["medical negligence", "wrongful death"],
        "setting": "emergency department",
        "what_happened": "A chest pain visit ended in a premature discharge.",
        "injury_or_loss": "The patient died the next day.",
        "key_issues": ["missed heart attack", "premature discharge"],
        "summary": SUMMARY,
    }
    reply.update(overrides)
    return reply


def prompt_json() -> dict:
    text, error = load_reader_prompt()
    if error:
        raise AssertionError(error)
    start = text.index(JSON_MARKER) + len(JSON_MARKER)
    data, _end = json.JSONDecoder().raw_decode(text[start:].lstrip())
    return data


class FakeCompletions:

    def __init__(self, reply: dict):
        self.reply = reply
        self.requests = []

    def create(self, **kwargs) -> SimpleNamespace:
        self.requests.append(kwargs)
        usage = SimpleNamespace(cost=0.01, prompt_tokens=11000, completion_tokens=900,
                                completion_tokens_details=SimpleNamespace(reasoning_tokens=120))
        message = SimpleNamespace(content=json.dumps(self.reply))
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               usage=usage, provider="CoreWeave")


class FakeClient:

    def __init__(self, reply: dict):
        self.completions = FakeCompletions(reply)
        self.chat = SimpleNamespace(completions=self.completions)


class TestBuildReaderPrompt(unittest.TestCase):

    def test_prompt_fills_with_the_text_only(self):
        result = build_reader_prompt("Read the complaint:\n{{pdf_text}}", "COMPLAINT TEXT")

        self.assertEqual(result, ("Read the complaint:\nCOMPLAINT TEXT", None))

    def test_text_with_placeholders_is_not_filled_again(self):
        result, error = build_reader_prompt("{{pdf_text}}", "the document says {{pdf_text}} here")

        self.assertIsNone(error)
        self.assertEqual(result, "the document says {{pdf_text}} here")

    def test_missing_text_placeholder_returns_an_error(self):
        result, error = build_reader_prompt("Read this complaint.", "COMPLAINT TEXT")

        self.assertIsNone(result)
        self.assertIn("pdf_text", error)


class TestThePromptFile(unittest.TestCase):

    def test_prompt_names_no_expert_and_no_fit(self):
        text, error = load_reader_prompt()
        self.assertIsNone(error)

        lowered = text.lower()
        for word in ("expert_fit", "fit_reason", "confidence_score", "outreach",
                     "strong_fit", "possible_fit", "not_fit", "fit"):
            with self.subTest(word=word):
                self.assertNotIn(word, lowered)

        profiles, error = load_profiles(DEFAULT_PROFILES_PATH)
        self.assertIsNone(error)
        for expert in profiles:
            with self.subTest(expert=expert):
                self.assertNotIn(expert, lowered)

    def test_reading_keys_match_the_prompt(self):
        data = prompt_json()

        self.assertEqual(set(data), set(READING_KEYS))
        self.assertEqual(len(data["attorneys"]), 1)
        self.assertEqual(set(data["attorneys"][0]), set(ATTORNEY_KEYS))


class TestValidateReading(unittest.TestCase):

    def test_attorneys_are_cleaned_and_side_is_normalized(self):
        data = reading_reply()
        data["attorneys"] = [
            attorney(first="Ana", email=" ANA@Example-Firm.test ", side="Plaintiff"),
            attorney(first="Ana", email="ana@example-firm.test", side="plaintiff"),
            attorney(side="witness"),
            attorney(first="Bo", side=None),
        ]

        reading, error = validate_reading(data)

        self.assertIsNone(error)
        self.assertEqual(len(reading["attorneys"]), 2)
        self.assertEqual(reading["attorneys"][0]["email"], "ana@example-firm.test")
        self.assertEqual(reading["attorneys"][0]["side"], "plaintiff")
        self.assertEqual(reading["attorneys"][1]["side"], "unknown")

    def test_other_side_is_kept(self):
        data = reading_reply()
        data["attorneys"] = [attorney(first="Cy", side="other")]

        reading, error = validate_reading(data)

        self.assertIsNone(error)
        self.assertEqual(reading["attorneys"][0]["side"], "other")

    def test_lists_that_are_not_lists_become_empty(self):
        data = reading_reply(plaintiffs="Jordan Parker", defendants=None, claims="negligence",
                             key_issues={"one": "two"})

        reading, error = validate_reading(data)

        self.assertIsNone(error)
        self.assertEqual(reading["plaintiffs"], [])
        self.assertEqual(reading["defendants"], [])
        self.assertEqual(reading["claims"], [])
        self.assertEqual(reading["key_issues"], [])

    def test_attorneys_not_a_list_is_an_error_with_the_keys(self):
        data = reading_reply(attorneys="Ana Ruiz")

        reading, error = validate_reading(data)

        self.assertIsNone(reading)
        self.assertTrue(error.startswith("attorneys is missing or not a list (keys: "))

    def test_summary_of_exactly_the_minimum_length_is_kept(self):
        data = reading_reply(summary="s" * READER_SUMMARY_MIN_CHARS)

        reading, error = validate_reading(data)

        self.assertIsNone(error)
        self.assertEqual(len(reading["summary"]), READER_SUMMARY_MIN_CHARS)

    def test_input_is_not_changed(self):
        data = reading_reply()
        data["plaintiffs"] = "not a list"
        data["attorneys"] = [attorney(first="Ana", email="ANA@Example-Firm.test", side="Plaintiff")]
        before = copy.deepcopy(data)

        reading, error = validate_reading(data)

        self.assertIsNone(error)
        self.assertEqual(data, before)
        self.assertIsNot(reading, data)
        self.assertIsNot(reading["attorneys"], data["attorneys"])


class TestReadCase(unittest.TestCase):

    def test_call_uses_the_rules_and_the_limit(self):
        client = FakeClient(reading_reply())

        reading, cost, meta, error = read_case(client, "{{pdf_text}}", "COMPLAINT TEXT")

        self.assertIsNone(error)
        self.assertEqual(reading["case_name_short"], "Parker v Mercy Hospital")
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(meta["provider"], "CoreWeave")
        self.assertEqual(meta["tokens_in"], 11000)
        request = client.completions.requests[0]
        self.assertEqual(request["model"], READER_MODEL)
        self.assertEqual(request["extra_body"], {"provider": EXTRACT_PROVIDER})
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["max_tokens"], READER_MAX_TOKENS)
        self.assertIn("COMPLAINT TEXT", request["messages"][0]["content"])

    def test_short_or_missing_summary_is_an_error_with_its_cost(self):
        for summary in ("Too short.", None):
            with self.subTest(summary=summary):
                reply = reading_reply()
                if summary is None:
                    del reply["summary"]
                else:
                    reply["summary"] = summary
                client = FakeClient(reply)

                reading, cost, meta, error = read_case(client, "{{pdf_text}}", "COMPLAINT TEXT")

                self.assertIsNone(reading)
                self.assertAlmostEqual(cost, 0.01)
                self.assertEqual(meta["provider"], "CoreWeave")
                self.assertEqual(error, "reader: summary is missing or too short")

    def test_a_wrapped_reading_is_used(self):
        client = FakeClient({"type": "json_object", "response": json.dumps(reading_reply())})

        reading, cost, _, error = read_case(client, "{{pdf_text}}", "COMPLAINT TEXT")

        self.assertIsNone(error)
        self.assertEqual(reading["case_name_short"], "Parker v Mercy Hospital")
        self.assertAlmostEqual(cost, 0.01)

    def test_a_stub_reading_is_an_error_that_shows_its_type(self):
        client = FakeClient({"type": "json_object"})

        reading, cost, _, error = read_case(client, "{{pdf_text}}", "COMPLAINT TEXT")

        self.assertIsNone(reading)
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(error, "reader: attorneys is missing or not a list (keys: type=json_object)")


class TestReaderVersion(unittest.TestCase):

    def test_version_changes_with_prompt_and_model(self):
        base = reader_version("Read the complaint.")

        self.assertEqual(base, reader_version("Read the complaint."))
        self.assertEqual(base, reader_version("Read   the\r\ncomplaint.\n"))
        self.assertNotEqual(base, reader_version("Read the claim."))
        self.assertNotEqual(base, reader_version("Read the complaint.", model="another/model"))
        self.assertEqual(len(base), 12)


if __name__ == "__main__":
    unittest.main()
