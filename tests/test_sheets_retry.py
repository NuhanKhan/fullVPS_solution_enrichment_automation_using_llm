import unittest
from unittest.mock import patch

import httplib2
from googleapiclient.errors import HttpError

from enrichment.sheets_retry import execute, is_rate_limited


def http_error(status: int, message: str = "boom") -> HttpError:
    return HttpError(
        resp=httplib2.Response({"status": status}),
        content=f'{{"error": {{"message": "{message}"}}}}'.encode(),
    )


def rate_limit_error() -> HttpError:
    return http_error(429, "Quota exceeded for quota metric 'Read requests'")


class FakeRequest:
    """A Google request that raises or returns each outcome in turn."""

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = 0

    def execute(self) -> dict:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestIsRateLimited(unittest.TestCase):

    def test_only_http_429_counts_as_rate_limited(self):
        self.assertTrue(is_rate_limited(rate_limit_error()))
        self.assertFalse(is_rate_limited(http_error(403)))
        self.assertFalse(is_rate_limited(http_error(404)))
        self.assertFalse(is_rate_limited(http_error(500)))
        self.assertFalse(is_rate_limited(http_error(503)))
        self.assertFalse(is_rate_limited(OSError("connection reset")))


class TestExecute(unittest.TestCase):

    def test_result_is_returned_without_waiting_when_the_first_try_works(self):
        request = FakeRequest([{"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            result = execute(request)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 1)
        sleep.assert_not_called()

    def test_rate_limited_call_waits_then_succeeds(self):
        request = FakeRequest([rate_limit_error(), rate_limit_error(), {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            result = execute(request)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])

    def test_gives_up_after_all_waits_and_raises_the_429(self):
        request = FakeRequest([rate_limit_error() for _ in range(5)])

        with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(HttpError) as raised:
            execute(request)

        self.assertEqual(raised.exception.resp.status, 429)
        self.assertEqual(request.calls, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10, 20, 40])

    def test_server_error_is_not_retried(self):
        # A 5xx may have happened after the write was done, so repeating it could write rows twice.
        request = FakeRequest([http_error(503), {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(HttpError):
            execute(request)

        self.assertEqual(request.calls, 1)
        sleep.assert_not_called()

    def test_permission_error_is_not_retried(self):
        request = FakeRequest([http_error(403), {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(HttpError):
            execute(request)

        self.assertEqual(request.calls, 1)
        sleep.assert_not_called()

    def test_network_error_is_not_retried(self):
        request = FakeRequest([OSError("connection reset"), {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(OSError):
            execute(request)

        self.assertEqual(request.calls, 1)
        sleep.assert_not_called()

    def test_warning_does_not_contain_the_request_url(self):
        error = HttpError(
            resp=httplib2.Response({"status": 429}),
            content=b'{"error": {"message": "Quota exceeded"}}',
            uri="https://sheets.googleapis.com/v4/spreadsheets/secret-sheet-id/values/A1:Z9",
        )
        request = FakeRequest([error, {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep"), self.assertLogs(level="WARNING") as captured:
            execute(request)

        text = "\n".join(captured.output)
        self.assertIn("rate limited", text)
        self.assertNotIn("secret-sheet-id", text)
        self.assertNotIn("https://", text)


if __name__ == "__main__":
    unittest.main()
