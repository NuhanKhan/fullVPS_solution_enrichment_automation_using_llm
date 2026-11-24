import unittest
from types import SimpleNamespace

from enrichment.config import (
    EXTRACT_PROVIDER,
    MATCH_MAX_MATCHES,
    MATCH_MAX_TOKENS,
    MATCH_MODEL,
)
from enrichment.matchmaker import (
    match_case,
    match_version,
    parse_matches,
    profiles_text,
)

EXPERT_A = "expert-a"
EXPERT_B = "expert-b"
EXPERT_C = "expert-c"
EXPERT_D = "expert-d"

PROMPTS = {
    "system": "Experts:\n{{profiles}}\nAt most {{max_matches}}.",
    "user": "<<<SUMMARY\n{{summary}}\nSUMMARY>>>",
}


def profile(specialty: str, accepts: list, rejects: list | None = None) -> dict:
    return {
        "specialty": specialty,
        "group": "engineering",
        "accepts": accepts,
        "rejects": rejects or [],
        "draft": True,
    }


def profiles() -> dict:
    return {
        EXPERT_A: profile("Forklift safety", ["forklift tip-over", "industrial equipment"]),
        EXPERT_B: profile("Dog behavior", ["dog bites", "animal handling"]),
    }


class FakeCompletions:

    def __init__(self, content: str, cost: float = 0.002, provider: str = "CoreWeave"):
        self.content = content
        self.cost = cost
        self.provider = provider
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=self.content),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(
                cost=self.cost,
                prompt_tokens=10,
                completion_tokens=20,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=3),
            ),
            provider=self.provider,
        )


def fake_client(content: str, cost: float = 0.002) -> SimpleNamespace:
    completions = FakeCompletions(content, cost)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def messages_of(client: SimpleNamespace) -> list[dict]:
    return client.chat.completions.kwargs["messages"]


class TestProfilesText(unittest.TestCase):

    def test_profiles_text_is_the_same_for_any_order(self):
        first = profiles()
        second = {EXPERT_B: first[EXPERT_B], EXPERT_A: first[EXPERT_A]}

        self.assertEqual(profiles_text(first), profiles_text(second))
        self.assertLess(profiles_text(first).index(EXPERT_A), profiles_text(first).index(EXPERT_B))


class TestMatchCase(unittest.TestCase):

    def test_prompt_holds_the_summary_and_nothing_else_of_the_case(self):
        client = fake_client('{"matches": []}')
        the_case = {
            "url": "https://example.com/secret.pdf",
            "summary": "A patient fell in a hallway.",
            "nature_of_suit": "MARKER_NATURE",
            "judged": {"MARKER_EXPERT": "strong_fit"},
        }

        match_case(client, PROMPTS, profiles(), the_case["summary"])

        messages = messages_of(client)
        joined = "\n".join(message["content"] for message in messages)
        self.assertIn(the_case["summary"], joined)
        for marker in ("MARKER_NATURE", "MARKER_EXPERT", "https://example.com/secret.pdf"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, joined)

    def test_system_message_is_identical_for_two_cases(self):
        first = fake_client('{"matches": []}')
        second = fake_client('{"matches": []}')

        match_case(first, PROMPTS, profiles(), "A patient fell.")
        match_case(second, PROMPTS, profiles(), "A driver crashed.")

        self.assertEqual(messages_of(first)[0]["content"], messages_of(second)[0]["content"])

    def test_summary_with_placeholders_is_not_filled_again(self):
        client = fake_client('{"matches": []}')
        summary = "The words {{profiles}} and {{max_matches}} are literal here."

        match_case(client, PROMPTS, profiles(), summary)

        user_message = messages_of(client)[1]["content"]
        self.assertIn("{{profiles}}", user_message)
        self.assertIn("{{max_matches}}", user_message)

    def test_reply_without_matches_is_an_error_with_its_cost(self):
        client = fake_client('{"foo": 1}', cost=0.004)

        matches, cost, meta, error = match_case(client, PROMPTS, profiles(), "A patient fell.")

        self.assertIsNone(matches)
        self.assertAlmostEqual(cost, 0.004)
        self.assertEqual(error, "match: matches is missing or not a list")
        self.assertEqual(meta["provider"], "CoreWeave")

    def test_call_uses_the_allowed_providers_and_the_token_limit(self):
        client = fake_client('{"matches": []}')

        match_case(client, PROMPTS, profiles(), "A patient fell.")

        kwargs = client.chat.completions.kwargs
        self.assertEqual(kwargs["model"], MATCH_MODEL)
        self.assertEqual(kwargs["max_tokens"], MATCH_MAX_TOKENS)
        self.assertEqual(kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(kwargs["extra_body"]["provider"], EXTRACT_PROVIDER)


class TestParseMatches(unittest.TestCase):

    def test_unknown_expert_is_dropped_and_counted(self):
        reply = '{"matches": [{"expert": "nobody", "fit": "strong_fit", "confidence": 80, "reason": "x"}]}'

        matches, dropped, error = parse_matches(reply, {EXPERT_A}, MATCH_MAX_MATCHES)

        self.assertIsNone(error)
        self.assertEqual(matches, [])
        self.assertEqual(dropped["unknown_expert"], 1)

    def test_bad_fit_and_repeat_are_dropped(self):
        reply = (
            '{"matches": ['
            '{"expert": "expert-a", "fit": "not_fit", "confidence": 80, "reason": "x"},'
            '{"expert": "expert-a", "fit": "strong_fit", "confidence": 80, "reason": "x"},'
            '{"expert": "expert-a", "fit": "possible_fit", "confidence": 80, "reason": "x"}'
            ']}'
        )

        matches, dropped, error = parse_matches(reply, {EXPERT_A}, MATCH_MAX_MATCHES)

        self.assertIsNone(error)
        self.assertEqual([entry["expert"] for entry in matches], [EXPERT_A])
        self.assertEqual(dropped["bad_fit"], 1)
        self.assertEqual(dropped["repeated"], 1)

    def test_confidence_is_clamped(self):
        reply = (
            '{"matches": ['
            '{"expert": "expert-a", "fit": "strong_fit", "confidence": -5, "reason": "x"},'
            '{"expert": "expert-b", "fit": "strong_fit", "confidence": 150, "reason": "x"},'
            '{"expert": "expert-c", "fit": "strong_fit", "confidence": "high", "reason": "x"},'
            '{"expert": "expert-d", "fit": "strong_fit", "reason": "x"}'
            ']}'
        )

        matches, _dropped, error = parse_matches(
            reply, {EXPERT_A, EXPERT_B, EXPERT_C, EXPERT_D}, MATCH_MAX_MATCHES
        )

        self.assertIsNone(error)
        self.assertEqual([entry["confidence"] for entry in matches], [0, 100, 0, 0])

    def test_order_is_kept_and_cut(self):
        reply = (
            '{"matches": ['
            '{"expert": "expert-b", "fit": "possible_fit", "confidence": 50, "reason": "b"},'
            '{"expert": "expert-a", "fit": "strong_fit", "confidence": 90, "reason": "a"},'
            '{"expert": "expert-c", "fit": "strong_fit", "confidence": 70, "reason": "c"}'
            ']}'
        )

        matches, _dropped, error = parse_matches(reply, {EXPERT_A, EXPERT_B, EXPERT_C}, 2)

        self.assertIsNone(error)
        self.assertEqual([entry["expert"] for entry in matches], [EXPERT_B, EXPERT_A])

    def test_empty_list_is_a_good_answer(self):
        matches, dropped, error = parse_matches('{"matches": []}', {EXPERT_A}, MATCH_MAX_MATCHES)

        self.assertIsNone(error)
        self.assertEqual(matches, [])
        self.assertEqual(dropped, {"unknown_expert": 0, "bad_fit": 0, "repeated": 0})


class TestMatchVersion(unittest.TestCase):

    def test_version_changes_with_prompts_profiles_model_and_limit(self):
        base = match_version(PROMPTS, profiles(), MATCH_MODEL, MATCH_MAX_MATCHES)

        other_system = {"system": PROMPTS["system"] + " Extra.", "user": PROMPTS["user"]}
        other_user = {"system": PROMPTS["system"], "user": PROMPTS["user"] + " Extra."}
        other_profiles = profiles()
        other_profiles[EXPERT_A]["specialty"] = "A different specialty"

        self.assertNotEqual(base, match_version(other_system, profiles(), MATCH_MODEL, MATCH_MAX_MATCHES))
        self.assertNotEqual(base, match_version(other_user, profiles(), MATCH_MODEL, MATCH_MAX_MATCHES))
        self.assertNotEqual(base, match_version(PROMPTS, other_profiles, MATCH_MODEL, MATCH_MAX_MATCHES))
        self.assertNotEqual(base, match_version(PROMPTS, profiles(), "another/model", MATCH_MAX_MATCHES))
        self.assertNotEqual(base, match_version(PROMPTS, profiles(), MATCH_MODEL, MATCH_MAX_MATCHES + 1))
        self.assertEqual(base, match_version(PROMPTS, profiles(), MATCH_MODEL, MATCH_MAX_MATCHES))
        self.assertEqual(len(base), 12)


if __name__ == "__main__":
    unittest.main()
