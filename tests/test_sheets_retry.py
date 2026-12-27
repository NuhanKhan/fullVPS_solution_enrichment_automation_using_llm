import http.client
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httplib2
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError

from enrichment.sheets_retry import (
    drop_connections,
    execute,
    is_broken_connection,
    is_rate_limited,
    is_server_error,
)


def http_error(status: int, message: str = "boom") -> HttpError:
    return HttpError(
        resp=httplib2.Response({"status": status}),
        content=f'{{"error": {{"message": "{message}"}}}}'.encode(),
    )


def rate_limit_error() -> HttpError:
    return http_error(429, "Quota exceeded for quota metric 'Read requests'")


def broken_pipe() -> BrokenPipeError:
    return BrokenPipeError(32, "Broken pipe")


class FakeRequest:
    """A Google request that raises or returns each outcome in turn."""

    def __init__(self, outcomes: list, http=None, order: list | None = None):
        self.outcomes = list(outcomes)
        self.http = http
        self.order = order
        self.calls = 0

    def execute(self) -> dict:
        self.calls += 1
        if self.order is not None:
            self.order.append("call")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakePooledHttp:
    """A pooled connection like httplib2's: one connection object, reused until close()."""

    def __init__(self, order: list | None = None):
        self.order = order if order is not None else []
        self.connections = {"sheets.googleapis.com": "dead"}
        self.drops = 0

    def close(self) -> None:
        self.drops += 1
        self.connections.clear()
        self.order.append("drop")


class ConnectionAwareRequest:
    """Fails while the pooled connection is the dead one, works once close() replaced it."""

    def __init__(self, http: FakePooledHttp):
        self.http = http
        self.calls = 0

    def execute(self) -> dict:
        self.calls += 1
        if self.http.connections.get("sheets.googleapis.com") == "dead":
            raise broken_pipe()
        return {"values": [["a"]]}


class TestIsRateLimited(unittest.TestCase):

    def test_only_http_429_counts_as_rate_limited(self):
        self.assertTrue(is_rate_limited(rate_limit_error()))
        self.assertFalse(is_rate_limited(http_error(403)))
        self.assertFalse(is_rate_limited(http_error(404)))
        self.assertFalse(is_rate_limited(http_error(500)))
        self.assertFalse(is_rate_limited(http_error(503)))
        self.assertFalse(is_rate_limited(OSError("connection reset")))


class TestIsServerError(unittest.TestCase):

    def test_only_a_failure_on_google_s_side_counts(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                self.assertTrue(is_server_error(http_error(status)))
        for status in (400, 403, 404, 429, 501):
            with self.subTest(status=status):
                self.assertFalse(is_server_error(http_error(status)))
        self.assertFalse(is_server_error(broken_pipe()))


class TestIsBrokenConnection(unittest.TestCase):

    def test_broken_connection_kinds_are_recognised(self):
        errors = [
            BrokenPipeError(32, "Broken pipe"),
            ConnectionResetError(104, "Connection reset by peer"),
            ConnectionAbortedError(103, "Software caused connection abort"),
            ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            TimeoutError("timed out"),
            httplib2.ServerNotFoundError("Unable to find the server"),
            TransportError("transport boom"),
        ]

        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.assertTrue(is_broken_connection(error))

    def test_http_errors_and_other_os_errors_are_not_broken_connections(self):
        self.assertFalse(is_broken_connection(rate_limit_error()))
        self.assertFalse(is_broken_connection(http_error(500)))
        self.assertFalse(is_broken_connection(FileNotFoundError(2, "No such file or directory")))
        self.assertFalse(is_broken_connection(OSError("connection reset")))
        self.assertFalse(is_broken_connection(ValueError("boom")))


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

    def test_safe_call_waits_out_a_server_error(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                request = FakeRequest([http_error(status), http_error(status), {"values": [["a"]]}])

                with patch("enrichment.sheets_retry.time.sleep") as sleep:
                    result = execute(request, repeat_safe=True)

                self.assertEqual(result, {"values": [["a"]]})
                self.assertEqual(request.calls, 3)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15])

    def test_safe_call_gives_up_after_all_server_error_waits(self):
        request = FakeRequest([http_error(503) for _ in range(5)])

        with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(HttpError) as raised:
            execute(request, repeat_safe=True)

        self.assertEqual(raised.exception.resp.status, 503)
        self.assertEqual(request.calls, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15, 30, 60])

    def test_safe_call_does_not_repeat_a_refusal(self):
        for status in (400, 403, 404):
            with self.subTest(status=status):
                request = FakeRequest([http_error(status), {"values": [["a"]]}])

                with patch("enrichment.sheets_retry.time.sleep") as sleep, self.assertRaises(HttpError):
                    execute(request, repeat_safe=True)

                self.assertEqual(request.calls, 1)
                sleep.assert_not_called()

    def test_all_three_kinds_of_failure_are_counted_apart(self):
        request = FakeRequest([
            http_error(503), rate_limit_error(), broken_pipe(),
            http_error(503), rate_limit_error(), broken_pipe(), {"values": [["a"]]},
        ], FakePooledHttp())

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            execute(request, repeat_safe=True)

        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 5, 1, 15, 10, 5])

    def test_server_error_warning_names_the_status_but_no_link(self):
        error = HttpError(
            resp=httplib2.Response({"status": 503}),
            content=b'{"error": {"message": "The service is currently unavailable."}}',
            uri="https://sheets.googleapis.com/v4/spreadsheets/secret-sheet-id/values/A1:Z9",
        )
        request = FakeRequest([error, {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep"), self.assertLogs(level="WARNING") as captured:
            execute(request, repeat_safe=True)

        text = "\n".join(captured.output)
        self.assertIn("503", text)
        self.assertIn("try 1 of 4", text)
        self.assertNotIn("secret-sheet-id", text)

    def test_server_error_is_not_retried_on_an_unsafe_call(self):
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

    def test_safe_call_reconnects_and_succeeds(self):
        order = []
        http = FakePooledHttp(order)
        request = FakeRequest([broken_pipe(), {"values": [["a"]]}], http, order)

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            result = execute(request, repeat_safe=True)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 2)
        self.assertEqual(http.drops, 1)
        self.assertEqual(order, ["call", "drop", "call"])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_safe_call_gives_up_after_all_waits(self):
        error = broken_pipe()
        request = FakeRequest([error, error, error, error], FakePooledHttp())

        with patch("enrichment.sheets_retry.time.sleep") as sleep, \
                self.assertRaises(BrokenPipeError) as raised:
            execute(request, repeat_safe=True)

        self.assertIs(raised.exception, error)
        self.assertEqual(request.calls, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 5, 15])

    def test_unsafe_call_is_not_repeated_but_drops_the_connection(self):
        http = FakePooledHttp()
        request = FakeRequest([broken_pipe(), {"values": [["a"]]}], http)

        with patch("enrichment.sheets_retry.time.sleep") as sleep, \
                self.assertRaises(BrokenPipeError):
            execute(request)

        self.assertEqual(request.calls, 1)
        self.assertEqual(http.drops, 1)
        sleep.assert_not_called()

    def test_rate_limit_and_broken_connection_on_one_call_are_counted_apart(self):
        request = FakeRequest([
            rate_limit_error(),
            broken_pipe(),
            rate_limit_error(),
            broken_pipe(),
            {"values": [["a"]]},
        ], FakePooledHttp())

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            result = execute(request, repeat_safe=True)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 1, 10, 5])

    def test_rate_limit_still_retries_an_unsafe_call(self):
        request = FakeRequest([rate_limit_error(), {"values": [["a"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            result = execute(request)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5])

    def test_drop_connections_survives_a_request_without_http(self):
        drop_connections(SimpleNamespace())
        drop_connections(SimpleNamespace(http=None))

        class AlreadyClosedHttp:
            def close(self) -> None:
                raise OSError("already closed")

        drop_connections(SimpleNamespace(http=AlreadyClosedHttp()))

    def test_warning_has_no_link_or_id(self):
        error = BrokenPipeError(
            32, "[Errno 32] Broken pipe https://sheets.googleapis.com/v4/spreadsheets/"
                "secret-sheet-id/values/A1",
        )
        request = FakeRequest([error, {"values": [["a"]]}], FakePooledHttp())

        with patch("enrichment.sheets_retry.time.sleep"), self.assertLogs(level="WARNING") as captured:
            execute(request, repeat_safe=True)

        text = "\n".join(captured.output)
        self.assertIn("connection broken", text)
        self.assertIn("try 1 of 3", text)
        self.assertNotIn("secret-sheet-id", text)
        self.assertNotIn("https://", text)

    def test_dead_connection_object_is_not_used_again(self):
        http = FakePooledHttp()
        request = ConnectionAwareRequest(http)

        with patch("enrichment.sheets_retry.time.sleep"):
            result = execute(request, repeat_safe=True)

        self.assertEqual(result, {"values": [["a"]]})
        self.assertEqual(request.calls, 2)
        self.assertEqual(http.drops, 1)


if __name__ == "__main__":
    unittest.main()
