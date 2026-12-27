import http.client
import logging
import ssl
import time

import httplib2
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from enrichment.config import (
    SHEETS_RECONNECT_WAITS,
    SHEETS_RETRY_WAITS,
    SHEETS_SERVER_ERROR_WAITS,
    SHEETS_SERVER_ERRORS,
)

# Socket level failures that mean the connection died under the request.
BROKEN_CONNECTION_ERRORS = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    ssl.SSLEOFError,
    http.client.RemoteDisconnected,
    TimeoutError,
    httplib2.ServerNotFoundError,
    TransportError,
)

# What execute has to catch to inspect a failure. HttpError is handled apart.
REQUEST_ERRORS = (OSError, httplib2.HttpLib2Error, TransportError)


def is_rate_limited(error: Exception) -> bool:
    """True only for an HttpError that Google refused with 429."""

    if not isinstance(error, HttpError):
        return False
    if error.resp.status == 429:
        return True
    return False


def is_server_error(error: Exception) -> bool:
    """True for an HttpError where Google itself failed (500, 502, 503, 504)."""

    if not isinstance(error, HttpError):
        return False
    return error.resp.status in SHEETS_SERVER_ERRORS


def is_broken_connection(error: Exception) -> bool:
    """True for a connection that died, never for an answer Google sent.

    Any other OSError (a missing file is one too) and every HttpError are False.
    """

    if isinstance(error, HttpError):
        return False
    return isinstance(error, BROKEN_CONNECTION_ERRORS)


def drop_connections(request: HttpRequest) -> None:
    """Close and forget the pooled connections of the request's http object.

    httplib2 keeps the connection after a send error, so the next call would use the dead one.
    A request without an http (the fakes in the tests) is left alone, and closing never fails.
    """

    http = getattr(request, "http", None)
    if http is None:
        return
    try:
        close = getattr(http, "close", None)
        if close is not None:
            close()
            return
        connections = getattr(http, "connections", None)
        if connections is None:
            return
        for connection in list(connections.values()):
            connection.close()
        connections.clear()
    except (OSError, httplib2.HttpLib2Error):
        # Closing a socket the peer already dropped may fail; the next call must still run.
        logging.debug("sheets: closing the old connection failed")


def execute(request: HttpRequest, repeat_safe: bool = False) -> dict:
    """Run a Google Sheets request, waiting and retrying when the call may be repeated.

    A 429 is repeated for every call: Google refused the request and did nothing. A dropped
    connection or a server error is repeated only when repeat_safe is True, because neither proves
    Google did nothing: a fixed range gets the same values again, an append could write rows twice.
    Before a repeat the pooled connection is closed, since httplib2 keeps the dead one. Sheets
    calls are free, so the one-attempt paid rule does not apply.
    """

    rate_attempts = len(SHEETS_RETRY_WAITS)
    rate_number = 0
    reconnect_attempts = len(SHEETS_RECONNECT_WAITS)
    reconnect_number = 0
    server_attempts = len(SHEETS_SERVER_ERROR_WAITS)
    server_number = 0

    while True:
        try:
            return request.execute()
        except HttpError as e:
            if is_server_error(e) and repeat_safe and server_number < server_attempts:
                wait = SHEETS_SERVER_ERROR_WAITS[server_number]
                server_number += 1
                logging.warning(f"sheets: Google answered {e.resp.status}, waiting {wait} s "
                                f"(try {server_number} of {server_attempts})")
                time.sleep(wait)
                continue
            if not is_rate_limited(e):
                raise
            if rate_number >= rate_attempts:
                raise
            wait = SHEETS_RETRY_WAITS[rate_number]
            rate_number += 1
            logging.warning(f"sheets: rate limited, waiting {wait} s "
                            f"(try {rate_number} of {rate_attempts})")
            time.sleep(wait)
        except REQUEST_ERRORS as e:
            if not is_broken_connection(e):
                raise
            drop_connections(request)
            if not repeat_safe:
                raise
            if reconnect_number >= reconnect_attempts:
                raise
            wait = SHEETS_RECONNECT_WAITS[reconnect_number]
            reconnect_number += 1
            logging.warning(f"sheets: connection broken, reconnecting in {wait} s "
                            f"(try {reconnect_number} of {reconnect_attempts})")
            time.sleep(wait)
