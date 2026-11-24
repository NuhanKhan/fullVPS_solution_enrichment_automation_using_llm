"""The read-only Smartlead API client.

Only the four GET paths the copy needs can be requested, and the API key never leaves the query
string of the request: an error is built from scratch, never from an exception's text or a
response body, because all of those hold the key. Every request changes nothing, so a 429, a 5xx
or a dead connection may be tried again.
"""

import logging
import re
import time

import requests

from enrichment.config import (
    SMARTLEAD_BASE_URL,
    SMARTLEAD_MAX_TRIES,
    SMARTLEAD_PAGE_TIMEOUT,
    SMARTLEAD_PER_HOUR,
    SMARTLEAD_PER_MINUTE,
    SMARTLEAD_RETRY_STATUSES,
    SMARTLEAD_RETRY_WAIT,
)

MINUTE_SECONDS = 60
HOUR_SECONDS = 3600

ALLOWED_PATHS = (
    re.compile(r"/campaigns/"),
    re.compile(r"/campaigns/\d+/leads-export"),
    re.compile(r"/campaigns/\d+/statistics"),
    re.compile(r"/leads/fetch-categories"),
)

PATH_NOT_ALLOWED = "smartlead: path not allowed"


def path_allowed(path: str) -> bool:
    """True only for a full match of one of the four paths the copy asks for."""

    return any(pattern.fullmatch(path) for pattern in ALLOWED_PATHS)


def request_params(params: dict | None, api_key: str) -> dict:
    """The caller's query parameters plus the key, without changing the caller's dict."""

    query = dict(params or {})
    query["api_key"] = api_key
    return query


class SmartleadClient:
    """GET only, paced and retried inside, so the copy never has to know the account limits."""

    def __init__(self, api_key: str, session, sleep=time.sleep, clock=time.monotonic):
        self._api_key = api_key
        self._session = session
        self._sleep = sleep
        self._clock = clock
        self._attempts = []
        # Reads of config at construction, so a test can lower them on the instance.
        self.per_minute = SMARTLEAD_PER_MINUTE
        self.per_hour = SMARTLEAD_PER_HOUR

    def __repr__(self) -> str:
        return "SmartleadClient()"

    def get(self, path: str, params: dict | None = None,
            timeout: int = SMARTLEAD_PAGE_TIMEOUT) -> tuple[object | None, str | None]:
        """One paced GET. Returns (response, None) or (None, "smartlead: ...")."""

        if not path_allowed(path):
            return None, PATH_NOT_ALLOWED

        tries = 0
        while True:
            self._wait_for_a_slot()
            tries += 1
            try:
                response = self._session.get(
                    SMARTLEAD_BASE_URL + path,
                    params=request_params(params, self._api_key),
                    timeout=timeout,
                    allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                error = f"smartlead: {type(exc).__name__}"
                if tries >= SMARTLEAD_MAX_TRIES:
                    return None, error
                logging.warning(f"smartlead: {type(exc).__name__}, waiting "
                                f"{SMARTLEAD_RETRY_WAIT} s (try {tries} of {SMARTLEAD_MAX_TRIES})")
                self._sleep(SMARTLEAD_RETRY_WAIT)
                continue
            except requests.RequestException as exc:
                return None, f"smartlead: {type(exc).__name__}"

            if response.status_code in SMARTLEAD_RETRY_STATUSES:
                error = f"smartlead: HTTP {response.status_code}"
                if tries >= SMARTLEAD_MAX_TRIES:
                    return None, error
                logging.warning(f"smartlead: HTTP {response.status_code}, waiting "
                                f"{SMARTLEAD_RETRY_WAIT} s (try {tries} of {SMARTLEAD_MAX_TRIES})")
                self._sleep(SMARTLEAD_RETRY_WAIT)
                continue

            if 200 <= response.status_code < 300:
                return response, None
            return None, f"smartlead: HTTP {response.status_code}"

    def _wait_for_a_slot(self) -> None:
        """Stay under the minute and hour limits, counting every attempt made so far."""

        while True:
            now = self._clock()
            self._attempts = [attempt for attempt in self._attempts if now - attempt < HOUR_SECONDS]
            minute = [attempt for attempt in self._attempts if now - attempt < MINUTE_SECONDS]
            if len(minute) >= self.per_minute:
                wait = MINUTE_SECONDS - (now - minute[0])
            elif len(self._attempts) >= self.per_hour:
                wait = HOUR_SECONDS - (now - self._attempts[0])
            else:
                break
            self._sleep(max(wait, 0))
        self._attempts.append(self._clock())
