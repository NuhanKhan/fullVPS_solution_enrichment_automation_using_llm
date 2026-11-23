import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

from openai import APIError

from enrichment.config import (
    EXTRACT_MAX_TOKENS,
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    LOOKUP_PROVIDER,
    LOOKUP_PROVIDER_NAMES,
)
from enrichment.llm import chat, empty_meta, parse_json_response, reply_cost, reply_meta

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "enrichment"

PROVIDER = {"only": ["coreweave/fp8"], "zdr": True, "data_collection": "deny"}
PROVIDER_NAMES = ("CoreWeave",)


def api_error(message: str) -> APIError:
    """An APIError as the SDK raises it, without building an HTTP request."""

    error = APIError.__new__(APIError)
    Exception.__init__(error, message)
    return error


def reply(content: str = '{"a": 1}', cost: float = 0.01, provider: str | None = "CoreWeave",
          prompt_tokens: int = 120, completion_tokens: int = 30,
          reasoning_tokens: int = 7, finish_reason: str | None = "stop") -> SimpleNamespace:
    usage = SimpleNamespace(
        cost=cost,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning_tokens),
    )
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message)
    if finish_reason is not None:
        choice.finish_reason = finish_reason
    return SimpleNamespace(choices=[choice], usage=usage, provider=provider)


class FakeCompletions:

    def __init__(self, response: SimpleNamespace | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.requests = []

    def create(self, **kwargs) -> SimpleNamespace:
        self.requests.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


class FakeClient:

    def __init__(self, response: SimpleNamespace | None = None, error: Exception | None = None):
        self.completions = FakeCompletions(response, error)
        self.chat = SimpleNamespace(completions=self.completions)

    @property
    def requests(self) -> list[dict]:
        return self.completions.requests


class TestParseJsonResponse(unittest.TestCase):

    def test_plain_json_is_parsed(self):
        result = parse_json_response('{"a": 1}')
        self.assertEqual(result, ({"a": 1}, None))

    def test_markdown_fence_is_ignored(self):
        result = parse_json_response('```json\n{"a": 1}\n```')
        self.assertEqual(result, ({"a": 1}, None))

    def test_text_around_the_object_is_ignored(self):
        result = parse_json_response('Here you go: {"a": {"b": 2}} done')
        self.assertEqual(result, ({"a": {"b": 2}}, None))

    def test_no_object_returns_error(self):
        result, error = parse_json_response("sorry, I cannot help")
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_broken_json_returns_error(self):
        result, error = parse_json_response('{"a": 1,')
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_json_list_returns_error(self):
        result, error = parse_json_response('[{"a": 1}]')
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_empty_response_returns_error(self):
        result, error = parse_json_response("")
        self.assertIsNone(result)
        self.assertIsNotNone(error)


class TestReplyCost(unittest.TestCase):

    def test_cost_reported_by_openrouter_is_used(self):
        self.assertEqual(reply_cost(SimpleNamespace(cost=0.0123)), 0.0123)

    def test_missing_usage_counts_as_zero(self):
        self.assertEqual(reply_cost(None), 0.0)

    def test_usage_without_cost_counts_as_zero(self):
        self.assertEqual(reply_cost(SimpleNamespace(prompt_tokens=5)), 0.0)

    def test_null_cost_counts_as_zero(self):
        self.assertEqual(reply_cost(SimpleNamespace(cost=None)), 0.0)


class TestReplyMeta(unittest.TestCase):

    def test_meta_has_provider_and_tokens(self):
        meta = reply_meta(reply(provider="InferenceNet", prompt_tokens=11,
                                completion_tokens=22, reasoning_tokens=3))

        self.assertEqual(meta, {
            "provider": "InferenceNet",
            "tokens_in": 11,
            "tokens_out": 22,
            "tokens_reasoning": 3,
        })

    def test_meta_is_complete_when_usage_or_provider_is_missing(self):
        no_usage = SimpleNamespace(choices=[], usage=None, provider=None)
        no_details = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2),
            provider="CoreWeave",
        )

        self.assertEqual(reply_meta(no_usage), empty_meta())
        self.assertEqual(reply_meta(no_details), {
            "provider": "CoreWeave",
            "tokens_in": 5,
            "tokens_out": 2,
            "tokens_reasoning": 0,
        })


class TestChat(unittest.TestCase):

    def test_chat_sends_the_provider_rules(self):
        client = FakeClient(reply())

        content, cost, meta, error = chat(
            client, "model", [{"role": "user", "content": "hi"}], True, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(error)
        self.assertEqual(content, '{"a": 1}')
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(client.requests[0]["extra_body"], {"provider": PROVIDER})
        self.assertEqual(client.requests[0]["response_format"], {"type": "json_object"})
        self.assertEqual(meta["provider"], "CoreWeave")

    def test_chat_cannot_be_called_without_provider_rules(self):
        client = FakeClient(reply())

        with self.assertRaises(TypeError):
            chat(client, "model", [], False)

    def test_meta_is_returned_on_failure(self):
        client = FakeClient(error=api_error("the request failed"))

        with self.assertLogs(level="ERROR"):
            content, cost, meta, error = chat(client, "model", [], False, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(content)
        self.assertEqual(cost, 0.0)
        self.assertEqual(meta, empty_meta())
        self.assertIn("the request failed", error)

    def test_answer_from_another_provider_is_an_error_with_its_cost(self):
        client = FakeClient(reply(provider="SomewhereElse", cost=0.02))

        with self.assertLogs(level="ERROR") as captured:
            content, cost, meta, error = chat(client, "model", [], False, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(content)
        self.assertAlmostEqual(cost, 0.02)
        self.assertEqual(meta["provider"], "SomewhereElse")
        self.assertEqual(error, "answered by SomewhereElse, which is not allowed")
        self.assertIn("not allowed", "\n".join(captured.output))

    def test_answer_without_a_provider_name_is_an_error(self):
        client = FakeClient(reply(provider=None))

        with self.assertLogs(level="ERROR"):
            content, cost, meta, error = chat(client, "model", [], False, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(content)
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(meta["provider"], "")
        self.assertIn("not allowed", error)

    def test_reply_without_choices_and_provider_is_not_blamed_on_the_provider_rules(self):
        # OpenRouter can answer 200 with neither when the upstream failed
        response = SimpleNamespace(choices=[], usage=None)

        content, _, _, error = chat(FakeClient(response), "model", [], False, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(content)
        self.assertEqual(error, "model returned no choices")

    def test_no_allowed_provider_is_an_ordinary_llm_error(self):
        client = FakeClient(error=api_error("No endpoints found that match your provider preferences"))

        with self.assertLogs(level="ERROR"):
            content, cost, meta, error = chat(client, "model", [], False, PROVIDER, PROVIDER_NAMES)

        self.assertIsNone(content)
        self.assertEqual(cost, 0.0)
        self.assertEqual(meta, empty_meta())
        self.assertIn("No endpoints found", error)
        self.assertEqual(len(client.requests), 1)


class TestChatLimit(unittest.TestCase):

    def call(self, client, max_tokens=None):
        content, cost, _, error = chat(client, "test/model", [{"role": "user", "content": "hi"}], False,
                                       PROVIDER, PROVIDER_NAMES, max_tokens=max_tokens)
        return (content, cost, error)

    def test_max_tokens_is_sent_only_when_given(self):
        client = FakeClient(reply())

        self.call(client)
        self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertNotIn("max_tokens", client.requests[0])
        self.assertEqual(client.requests[1]["max_tokens"], EXTRACT_MAX_TOKENS)

    def test_normal_reply_is_unchanged(self):
        client = FakeClient(reply("the reply", 0.02))

        self.assertEqual(self.call(client, max_tokens=EXTRACT_MAX_TOKENS), ("the reply", 0.02, None))

    def test_cut_off_reply_is_an_error_with_its_cost(self):
        # Real case: a runaway reply spent $0.0878 twice and answered nothing
        client = FakeClient(reply("", 0.0878, finish_reason="length"))

        result = self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertEqual(result, (None, 0.0878, "test/model stopped at the limit of 40000 tokens"))

    def test_cut_off_reply_with_text_is_an_error_too(self):
        client = FakeClient(reply('{"attorneys": [', 0.048, finish_reason="length"))

        result = self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertEqual(result, (None, 0.048, "test/model stopped at the limit of 40000 tokens"))

    def test_empty_reply_names_the_finish_reason(self):
        result = self.call(FakeClient(reply("", 0.02)))

        self.assertEqual(result, (None, 0.02, "test/model returned an empty reply (finish reason: stop)"))

    def test_missing_finish_reason_reads_unknown(self):
        result = self.call(FakeClient(reply("", 0.02, finish_reason=None)))

        self.assertEqual(result, (None, 0.02, "test/model returned an empty reply (finish reason: unknown)"))

    def test_cut_off_reply_keeps_who_answered(self):
        _, _, meta, _ = chat(FakeClient(reply("", 0.0878, finish_reason="length")), "test/model", [], False,
                             PROVIDER, PROVIDER_NAMES, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertEqual(meta["provider"], "CoreWeave")


class TestProviderRulesEverywhere(unittest.TestCase):

    def test_every_chat_call_in_the_code_passes_rules(self):
        calls = 0
        for path in sorted(PACKAGE_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if not isinstance(node.func, ast.Name) or node.func.id != "chat":
                    continue
                calls += 1
                keywords = {keyword.arg for keyword in node.keywords}
                self.assertIn("provider", keywords, f"{path.name}:{node.lineno}")
                self.assertIn("provider_names", keywords, f"{path.name}:{node.lineno}")

        self.assertGreaterEqual(calls, 2)

    def test_order_and_only_name_the_same_endpoints(self):
        self.assertEqual(EXTRACT_PROVIDER["order"], EXTRACT_PROVIDER["only"])
        self.assertEqual(len(EXTRACT_PROVIDER["only"]), len(EXTRACT_PROVIDER_NAMES))

    def test_lower_precision_provider_comes_last(self):
        # It only answers when the others cannot. Every slug is one exact endpoint, so allowing
        # fp4 for the last one does not let the others run at fp4.
        self.assertEqual([slug for slug in EXTRACT_PROVIDER["order"] if slug.endswith("/fp4")],
                         EXTRACT_PROVIDER["order"][-1:])
        for slug in EXTRACT_PROVIDER["order"]:
            self.assertIn("/", slug)

    def test_rules_demand_no_retention_and_a_precision(self):
        for provider in (EXTRACT_PROVIDER, LOOKUP_PROVIDER):
            self.assertTrue(provider["only"])
            self.assertIs(provider["zdr"], True)
            self.assertEqual(provider["data_collection"], "deny")

        self.assertTrue(EXTRACT_PROVIDER["quantizations"])
        self.assertEqual(EXTRACT_PROVIDER_NAMES, ("CoreWeave", "InferenceNet", "OpenInference"))
        self.assertEqual(LOOKUP_PROVIDER_NAMES, ("Perplexity",))
