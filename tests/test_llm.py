import unittest
from types import SimpleNamespace

from enrichment.config import EXTRACT_MAX_TOKENS
from enrichment.llm import chat, parse_json_response, reply_cost

MODEL = "test/model"


class FakeUsage:

    def __init__(self, cost: float):
        self.cost = cost


class FakeMessage:

    def __init__(self, content: str):
        self.content = content


class FakeChoice:

    def __init__(self, content: str, finish_reason: str | None = None):
        self.message = FakeMessage(content)
        if finish_reason is not None:
            self.finish_reason = finish_reason


class FakeResponse:

    def __init__(self, content: str, cost: float, finish_reason: str | None):
        self.choices = [FakeChoice(content, finish_reason)]
        self.usage = FakeUsage(cost)


class FakeCompletions:

    def __init__(self, content: str = "the reply", cost: float = 0.02,
                 finish_reason: str | None = "stop"):
        self.content = content
        self.cost = cost
        self.finish_reason = finish_reason
        self.requests = []

    def create(self, **kwargs) -> FakeResponse:
        self.requests.append(kwargs)
        return FakeResponse(self.content, self.cost, self.finish_reason)


def fake_client(content: str = "the reply", cost: float = 0.02,
                finish_reason: str | None = "stop") -> tuple:
    completions = FakeCompletions(content, cost, finish_reason)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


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


class TestChat(unittest.TestCase):

    def call(self, client, max_tokens=None):
        return chat(client, MODEL, [{"role": "user", "content": "hi"}], False, max_tokens=max_tokens)

    def test_max_tokens_is_sent_only_when_given(self):
        client, completions = fake_client()

        self.call(client)
        self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertNotIn("max_tokens", completions.requests[0])
        self.assertEqual(completions.requests[1]["max_tokens"], EXTRACT_MAX_TOKENS)

    def test_normal_reply_is_unchanged(self):
        client, _ = fake_client("the reply", 0.02, "stop")

        self.assertEqual(self.call(client, max_tokens=EXTRACT_MAX_TOKENS), ("the reply", 0.02, None))

    def test_cut_off_reply_is_an_error_with_its_cost(self):
        # Real case: a runaway reply spent $0.0878 twice and answered nothing
        client, _ = fake_client("", 0.0878, "length")

        result = self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertEqual(result, (None, 0.0878, "test/model stopped at the limit of 40000 tokens"))

    def test_cut_off_reply_with_text_is_an_error_too(self):
        client, _ = fake_client('{"attorneys": [', 0.048, "length")

        result = self.call(client, max_tokens=EXTRACT_MAX_TOKENS)

        self.assertEqual(result, (None, 0.048, "test/model stopped at the limit of 40000 tokens"))

    def test_empty_reply_names_the_finish_reason(self):
        client, _ = fake_client("", 0.02, "stop")

        result = self.call(client)

        self.assertEqual(result, (None, 0.02, "test/model returned an empty reply (finish reason: stop)"))

    def test_missing_finish_reason_reads_unknown(self):
        client, _ = fake_client("", 0.02, None)

        result = self.call(client)

        self.assertEqual(result, (None, 0.02, "test/model returned an empty reply (finish reason: unknown)"))
