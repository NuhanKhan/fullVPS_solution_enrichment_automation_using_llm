import json
import unittest
from types import SimpleNamespace

import requests

from enrichment.hubspot_client import HubspotClient

API_KEY = "sk-hubspot-secret-key-123"
BASE_URL = "https://api.hubapi.com"
PROPERTIES_URL = f"{BASE_URL}/crm/v3/properties/contacts"
SEARCH_URL = f"{BASE_URL}/crm/v3/objects/contacts/search"


def response(status_code: int = 200, text: str | None = None, body=None) -> SimpleNamespace:
    if body is not None:
        text = json.dumps(body)
    if text is None:
        text = "{}"
    return SimpleNamespace(status_code=status_code, text=text, url=BASE_URL)


class FakeSession:
    """Answers each request in turn and records every call."""

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = []

    def get(self, url: str, **kwargs) -> SimpleNamespace:
        self.calls.append(("GET", url, kwargs))
        return self._next()

    def post(self, url: str, **kwargs) -> SimpleNamespace:
        self.calls.append(("POST", url, kwargs))
        return self._next()

    def _next(self) -> SimpleNamespace:
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeTime:
    """A monotonic clock that moves only when sleep is called."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(outcomes: list, time: FakeTime | None = None) -> HubspotClient:
    time = time or FakeTime()
    return HubspotClient(API_KEY, FakeSession(outcomes), sleep=time.sleep, clock=time.clock)


class TestClientSurface(unittest.TestCase):

    def test_only_properties_and_search_exist(self):
        client = make_client([])

        public_methods = [
            name for name in dir(client)
            if not name.startswith("_") and callable(getattr(client, name))
        ]

        self.assertEqual(public_methods, ["properties", "search"])

    def test_search_is_the_only_post_and_goes_to_the_search_url(self):
        client = make_client([
            response(body={"results": []}),
            response(body={"total": 0, "results": []}),
        ])

        client.properties()
        client.search({"limit": 1})

        posts = [call for call in client._session.calls if call[0] == "POST"]
        gets = [call for call in client._session.calls if call[0] == "GET"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], SEARCH_URL)
        self.assertEqual(len(gets), 1)
        self.assertEqual(gets[0][1], PROPERTIES_URL)

    def test_key_goes_only_in_the_authorization_header(self):
        client = make_client([
            response(body={"results": []}),
            response(body={"total": 0, "results": []}),
        ])

        client.properties()
        client.search({"limit": 1})

        for method, url, kwargs in client._session.calls:
            with self.subTest(method=method):
                self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {API_KEY}"})
                self.assertFalse(kwargs["allow_redirects"])
                self.assertNotIn(API_KEY, url)
                self.assertNotIn(API_KEY, str(kwargs.get("params")))
                self.assertNotIn(API_KEY, str(kwargs.get("json")))

    def test_key_is_not_in_repr(self):
        client = make_client([])

        self.assertNotIn(API_KEY, repr(client))


class TestErrors(unittest.TestCase):

    def test_redirect_is_an_error(self):
        client = make_client([response(302)])

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertEqual(error, "hubspot: HTTP 302")
        self.assertEqual(len(client._session.calls), 1)

    def test_key_is_never_in_an_error(self):
        body = json.dumps({
            "status": "error",
            "category": "VALIDATION_ERROR",
            "message": f"bad key {API_KEY}",
        })
        cases = [
            ("exception", [requests.ConnectionError(f"failed {API_KEY}") for _ in range(3)]),
            ("timeout", [requests.ReadTimeout(f"timed out with {API_KEY}") for _ in range(3)]),
            ("body and message", [response(400, text=body)]),
        ]

        for name, outcomes in cases:
            with self.subTest(case=name):
                client = make_client(outcomes)

                result, error = client.properties()

                self.assertIsNone(result)
                self.assertNotIn(API_KEY, error)

    def test_message_is_never_in_an_error(self):
        secret = "a-value-that-lives-in-the-message"
        body = json.dumps({
            "status": "error",
            "category": "VALIDATION_ERROR",
            "message": secret,
        })
        client = make_client([response(400, text=body)])

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertNotIn(secret, error)
        self.assertEqual(error, "hubspot: HTTP 400 VALIDATION_ERROR")

    def test_odd_category_is_left_out(self):
        body = json.dumps({"status": "error", "category": "not a category"})
        client = make_client([response(400, text=body)])

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertEqual(error, "hubspot: HTTP 400")

    def test_key_is_never_logged(self):
        secret = f"failed with {API_KEY}"
        client = make_client([requests.ConnectionError(secret) for _ in range(3)])

        with self.assertLogs(level="DEBUG") as captured:
            client.properties()

        text = "\n".join(captured.output)
        self.assertNotIn(API_KEY, text)

    def test_reply_that_is_not_json_is_an_error(self):
        client = make_client([response(200, text="<html>not json</html>")])

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertEqual(error, "hubspot: reply is not JSON")


class TestRetriesAndPacing(unittest.TestCase):

    def test_429_waits_and_tries_again(self):
        time = FakeTime()
        client = make_client([
            response(429),
            response(429),
            response(body={"results": []}),
        ], time)

        result, error = client.properties()

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(len(client._session.calls), 3)
        self.assertEqual(time.sleeps, [10, 10])

    def test_connection_error_waits_before_trying_again(self):
        cases = [
            ("ConnectionError", requests.ConnectionError("dropped")),
            ("ReadTimeout", requests.ReadTimeout("timed out")),
        ]
        for name, failure in cases:
            with self.subTest(case=name):
                time = FakeTime()
                client = make_client([failure, response(body={"results": []})], time)

                result, error = client.properties()

                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(len(client._session.calls), 2)
                self.assertEqual(time.sleeps, [10])

    def test_gives_up_after_three_tries(self):
        time = FakeTime()
        client = make_client([response(503) for _ in range(3)], time)

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertEqual(error, "hubspot: HTTP 503")
        self.assertEqual(len(client._session.calls), 3)
        self.assertEqual(time.sleeps, [10, 10])

    def test_400_is_not_tried_again(self):
        time = FakeTime()
        client = make_client([response(400)], time)

        result, error = client.properties()

        self.assertIsNone(result)
        self.assertEqual(error, "hubspot: HTTP 400")
        self.assertEqual(len(client._session.calls), 1)
        self.assertEqual(time.sleeps, [])

    def test_per_second_limit(self):
        time = FakeTime()
        client = make_client([response(body={"results": []}) for _ in range(5)], time)

        for _ in range(4):
            client.properties()
        self.assertEqual(time.sleeps, [])

        client.properties()

        self.assertEqual(len(client._session.calls), 5)
        self.assertEqual(time.sleeps, [1])

    def test_retries_count_towards_the_limit(self):
        time = FakeTime()
        client = make_client([
            response(429),
            response(body={"results": []}),
            response(body={"results": []}),
        ], time)
        client.per_second = 2
        client.retry_wait = 0.5

        first, error = client.properties()
        self.assertIsNone(error)
        self.assertIsNotNone(first)
        self.assertEqual(time.sleeps, [0.5])

        second, error = client.properties()

        self.assertIsNone(error)
        self.assertIsNotNone(second)
        self.assertEqual(time.sleeps, [0.5, 0.5])


if __name__ == "__main__":
    unittest.main()
