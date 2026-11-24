import unittest
from types import SimpleNamespace

import requests

from enrichment.smartlead_client import SmartleadClient

API_KEY = "sk-smartlead-secret-key-123"
BASE_URL = "https://server.smartlead.ai/api/v1"

BAD_PATHS = [
    "/campaigns/1/leads",
    "/campaigns/1/status",
    "/campaigns/create",
    "/campaigns/1/statistics/../status",
    "https://elsewhere.example/campaigns/",
    "/campaigns/1/statistics\n",
]


def response(status_code: int = 200, text: str = "{}") -> SimpleNamespace:
    return SimpleNamespace(status_code=status_code, text=text, url=f"{BASE_URL}/campaigns/?api_key={API_KEY}")


class FakeSession:
    """Answers each get in turn and records every call."""

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = []

    def get(self, url: str, **kwargs) -> SimpleNamespace:
        self.calls.append((url, kwargs))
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


def make_client(outcomes: list, time: FakeTime | None = None) -> SmartleadClient:
    time = time or FakeTime()
    return SmartleadClient(API_KEY, FakeSession(outcomes), sleep=time.sleep, clock=time.clock)


class TestClientSurface(unittest.TestCase):

    def test_only_get_exists(self):
        client = make_client([])

        public_methods = [
            name for name in dir(client)
            if not name.startswith("_") and callable(getattr(client, name))
        ]

        self.assertEqual(public_methods, ["get"])

    def test_key_is_not_in_repr(self):
        client = make_client([])

        self.assertNotIn(API_KEY, repr(client))

    def test_key_goes_in_the_query_as_api_key(self):
        client = make_client([response()])

        client.get("/campaigns/", params={"limit": 10})

        url, kwargs = client._session.calls[0]
        self.assertEqual(url, f"{BASE_URL}/campaigns/")
        self.assertEqual(kwargs["params"], {"limit": 10, "api_key": API_KEY})
        self.assertFalse(kwargs["allow_redirects"])


class TestAllowList(unittest.TestCase):

    def test_path_off_the_list_makes_no_request(self):
        for path in BAD_PATHS:
            with self.subTest(path=path):
                client = make_client([response()])

                result, error = client.get(path)

                self.assertIsNone(result)
                self.assertEqual(error, "smartlead: path not allowed")
                self.assertEqual(client._session.calls, [])

    def test_each_allowed_path_is_requested(self):
        paths = [
            "/campaigns/",
            "/campaigns/1/leads-export",
            "/campaigns/1/statistics",
            "/leads/fetch-categories",
        ]
        client = make_client([response() for _ in paths])

        for path in paths:
            result, error = client.get(path)
            self.assertIsNone(error)
            self.assertIsNotNone(result)


class TestErrors(unittest.TestCase):

    def test_redirect_is_an_error(self):
        client = make_client([response(302)])

        result, error = client.get("/campaigns/")

        self.assertIsNone(result)
        self.assertEqual(error, "smartlead: HTTP 302")
        self.assertEqual(len(client._session.calls), 1)

    def test_400_is_not_tried_again(self):
        time = FakeTime()
        client = make_client([response(400)], time)

        result, error = client.get("/campaigns/")

        self.assertIsNone(result)
        self.assertEqual(error, "smartlead: HTTP 400")
        self.assertEqual(len(client._session.calls), 1)
        self.assertEqual(time.sleeps, [])

    def test_key_is_never_in_an_error(self):
        secret = f"failed {BASE_URL}/campaigns/?api_key={API_KEY}"
        cases = [
            ("exception", [requests.ConnectionError(secret) for _ in range(3)]),
            ("body and url", [response(400, text=f"bad key {API_KEY}")]),
        ]

        for name, outcomes in cases:
            with self.subTest(case=name):
                client = make_client(outcomes)

                result, error = client.get("/campaigns/")

                self.assertIsNone(result)
                self.assertNotIn(API_KEY, error)
                self.assertNotIn("api_key", error)

    def test_timeout_is_named_without_its_text(self):
        secret = f"Read timed out for {BASE_URL}/campaigns/?api_key={API_KEY}"
        client = make_client([requests.ReadTimeout(secret) for _ in range(3)])

        result, error = client.get("/campaigns/")

        self.assertIsNone(result)
        self.assertEqual(error, "smartlead: ReadTimeout")
        self.assertEqual(len(client._session.calls), 3)

    def test_key_is_never_logged(self):
        secret = f"failed {BASE_URL}/campaigns/?api_key={API_KEY}"
        client = make_client([requests.ConnectionError(secret) for _ in range(3)])

        with self.assertLogs(level="DEBUG") as captured:
            client.get("/campaigns/")

        text = "\n".join(captured.output)
        self.assertNotIn(API_KEY, text)
        self.assertNotIn("api_key", text)


class TestRetriesAndPacing(unittest.TestCase):

    def test_429_waits_and_tries_again(self):
        time = FakeTime()
        client = make_client([response(429), response(429), response(200)], time)

        result, error = client.get("/campaigns/")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(len(client._session.calls), 3)
        self.assertEqual(time.sleeps, [61, 61])

    def test_gives_up_after_three_tries(self):
        time = FakeTime()
        client = make_client([response(503) for _ in range(3)], time)

        result, error = client.get("/campaigns/")

        self.assertIsNone(result)
        self.assertEqual(error, "smartlead: HTTP 503")
        self.assertEqual(len(client._session.calls), 3)
        self.assertEqual(time.sleeps, [61, 61])

    def test_minute_limit(self):
        time = FakeTime()
        client = make_client([response() for _ in range(51)], time)

        for _ in range(50):
            client.get("/campaigns/")
        self.assertEqual(time.sleeps, [])

        client.get("/campaigns/")

        self.assertEqual(len(client._session.calls), 51)
        self.assertEqual(time.sleeps, [60])

    def test_hour_limit(self):
        time = FakeTime()
        client = make_client([response() for _ in range(901)], time)
        client.per_minute = 100000  # keep the minute window out of this test

        for _ in range(900):
            client.get("/campaigns/")
        self.assertEqual(time.sleeps, [])

        client.get("/campaigns/")

        self.assertEqual(len(client._session.calls), 901)
        self.assertEqual(time.sleeps, [3600])

    def test_retries_count_towards_the_limits(self):
        time = FakeTime()
        client = make_client([response(429), response(200), response(200)], time)
        client.per_hour = 2

        first, error = client.get("/campaigns/")
        self.assertIsNone(error)
        self.assertIsNotNone(first)
        self.assertEqual(time.sleeps, [61])

        second, error = client.get("/campaigns/")

        self.assertIsNone(error)
        self.assertIsNotNone(second)
        self.assertEqual(time.sleeps, [61, 3539])


if __name__ == "__main__":
    unittest.main()
