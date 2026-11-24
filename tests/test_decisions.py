import unittest

import requests

from enrichment.config import (
    DECISIONS_PRICE_PER_MILLION,
    DECISIONS_URL,
    JEV_MODEL,
    JEV_PROVIDER,
    JEV_PROVIDER_NAMES,
    JEV_TIMEOUT,
)
from enrichment.decisions import ask_decisions

API_KEY = "SECRET_API_KEY_123"
STATE = {"complaint_summary": "SECRET_SUMMARY_TEXT"}
QUESTIONS = {"expert-a": {"type": "score", "instructions": "x", "criteria": ["0", "1", "2"]}}


class FakeResponse:

    def __init__(self, status_code: int = 200, payload: object = None,
                 json_error: Exception | None = None, text: str = ""):
        self.status_code = status_code
        self.payload = payload
        self.json_error = json_error
        self.text = text

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class FakeSession:

    def __init__(self, response: FakeResponse | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls = []

    def post(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return self.response


def payload(provider: str = "TypeSafe", cost: float | None = 0.00002,
            input_tokens: int = 476, output_tokens: int = 70,
            answers: object = None) -> dict:
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    if cost is not None:
        usage["cost"] = cost
    return {
        "answers": answers if answers is not None else {},
        "id": "answer-1",
        "model": "typesafe/jev-1.14-2026",
        "provider": provider,
        "usage": usage,
    }


def call(session):
    return ask_decisions(
        session, API_KEY, JEV_MODEL, STATE, QUESTIONS, JEV_PROVIDER,
        JEV_PROVIDER_NAMES, JEV_TIMEOUT,
    )


class TestRequest(unittest.TestCase):

    def test_request_has_the_data_rules_and_the_pinned_model(self):
        session = FakeSession(FakeResponse(payload=payload()))

        _answers, _cost, _meta, error = call(session)

        self.assertIsNone(error)
        url, kwargs = session.calls[0]
        self.assertEqual(url, DECISIONS_URL)
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(kwargs["json"], {
            "model": JEV_MODEL,
            "state": STATE,
            "questions": QUESTIONS,
            "provider": JEV_PROVIDER,
        })
        self.assertEqual(kwargs["timeout"], JEV_TIMEOUT)
        self.assertIs(kwargs["allow_redirects"], False)

    def test_one_attempt_only(self):
        session = FakeSession(error=requests.exceptions.ConnectionError("down"))

        _answers, cost, meta, error = call(session)

        self.assertEqual(len(session.calls), 1)
        self.assertEqual(cost, 0.0)
        self.assertEqual(meta["provider"], "")
        self.assertTrue(error.startswith("decisions: "))

    def test_redirect_is_an_error(self):
        session = FakeSession(FakeResponse(status_code=302))

        answers, cost, _meta, error = call(session)

        self.assertIsNone(answers)
        self.assertEqual(cost, 0.0)
        self.assertEqual(error, "decisions: HTTP 302")


class TestAnswerAndCost(unittest.TestCase):

    def test_cost_from_usage(self):
        session = FakeSession(FakeResponse(payload=payload(cost=0.00002)))

        answers, cost, meta, error = call(session)

        self.assertIsNone(error)
        self.assertEqual(answers, {})
        self.assertAlmostEqual(cost, 0.00002)
        self.assertEqual(meta, {
            "provider": "TypeSafe",
            "tokens_in": 476,
            "tokens_out": 70,
            "tokens_reasoning": 0,
        })

    def test_missing_cost_is_estimated_with_a_warning(self):
        session = FakeSession(FakeResponse(payload=payload(cost=None, input_tokens=476)))

        with self.assertLogs(level="WARNING") as logs:
            _answers, cost, _meta, error = call(session)

        self.assertIsNone(error)
        self.assertAlmostEqual(cost, 476 * DECISIONS_PRICE_PER_MILLION / 1_000_000)
        self.assertIn("estimated", "\n".join(logs.output).lower())

    def test_unknown_provider_is_a_warning(self):
        session = FakeSession(FakeResponse(payload=payload(provider="SomeoneElse")))

        with self.assertLogs(level="WARNING") as logs:
            answers, _cost, meta, error = call(session)

        self.assertIsNone(error)
        self.assertEqual(answers, {})
        self.assertEqual(meta["provider"], "SomeoneElse")
        self.assertIn("SomeoneElse", "\n".join(logs.output))

    def test_not_json_and_missing_answers(self):
        not_json = FakeSession(FakeResponse(json_error=ValueError("no json")))
        missing = FakeSession(FakeResponse(payload={"id": "answer-1", "usage": {"input_tokens": 5}}))

        answers, cost, _meta, error = call(not_json)
        self.assertIsNone(answers)
        self.assertEqual(cost, 0.0)
        self.assertEqual(error, "decisions: not JSON")

        answers, cost, _meta, error = call(missing)
        self.assertIsNone(answers)
        self.assertGreater(cost, 0.0)
        self.assertEqual(error, "decisions: answers is missing")


class TestSecretsStayOut(unittest.TestCase):

    def test_error_and_log_hold_no_key_body_or_summary(self):
        raising = FakeSession(error=requests.exceptions.ConnectionError(
            f"{API_KEY} {STATE['complaint_summary']}"
        ))
        body = f"{API_KEY} {STATE['complaint_summary']}"
        refusing = FakeSession(FakeResponse(status_code=400, text=body))

        for session in (raising, refusing):
            with self.subTest(session=type(session.error).__name__ if session.error else "400"):
                with self.assertLogs(level="ERROR") as logs:
                    _answers, _cost, _meta, error = call(session)

                joined = error + "\n" + "\n".join(logs.output)
                self.assertNotIn(API_KEY, joined)
                self.assertNotIn(STATE["complaint_summary"], joined)
                self.assertNotIn(body, joined)


if __name__ == "__main__":
    unittest.main()
