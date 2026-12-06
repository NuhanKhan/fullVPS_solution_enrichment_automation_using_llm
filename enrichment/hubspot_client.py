"""The read-only HubSpot contacts client.

Only the two reads the experts copy needs can be requested, and the service key never leaves the
Authorization header: an error is built from scratch, never from an exception's text or a
response body, because both can hold the key. Every request changes nothing, so a 429, a 5xx or a
dead connection may be tried again.
"""

import json
import logging
import re
import time

import requests

from enrichment.config import (
    HUBSPOT_BASE_URL,
    HUBSPOT_MAX_TRIES,
    HUBSPOT_PER_SECOND,
    HUBSPOT_RETRY_STATUSES,
    HUBSPOT_RETRY_WAIT,
    HUBSPOT_TIMEOUT,
)

PROPERTIES_URL = f"{HUBSPOT_BASE_URL}/crm/v3/properties/contacts"
SEARCH_URL = f"{HUBSPOT_BASE_URL}/crm/v3/objects/contacts/search"

WINDOW_SECONDS = 1

CATEGORY_PATTERN = re.compile(r"[A-Z_]{1,40}")


class HubspotClient:
    """Two fixed reads, paced and retried inside, so the copy never has to know the limits."""

    def __init__(self, api_key: str, session, sleep=time.sleep, clock=time.monotonic):
        self._api_key = api_key
        self._session = session
        self._sleep = sleep
        self._clock = clock
        self._attempts = []
        # Read from config at construction, so a test can lower them on the instance.
        self.per_second = HUBSPOT_PER_SECOND
        self.max_tries = HUBSPOT_MAX_TRIES
        self.retry_wait = HUBSPOT_RETRY_WAIT

    def __repr__(self) -> str:
        return "HubspotClient()"

    def properties(self) -> tuple[list | None, str | None]:
        """The account's contact properties. Returns (results, None) or (None, "hubspot: ...")."""

        payload, error = self._request("GET", PROPERTIES_URL, None)
        if error:
            return None, error
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            return None, "hubspot: reply has no results"
        return payload["results"], None

    def search(self, body: dict) -> tuple[dict | None, str | None]:
        """One contacts search. Returns (payload, None) or (None, "hubspot: ...")."""

        return self._request("POST", SEARCH_URL, body)

    def _request(self, method: str, url: str,
                 body: dict | None) -> tuple[object | None, str | None]:
        tries = 0
        while True:
            self._wait_for_a_slot()
            tries += 1
            try:
                if method == "GET":
                    response = self._session.get(
                        url,
                        headers=self._headers(),
                        timeout=HUBSPOT_TIMEOUT,
                        allow_redirects=False,
                    )
                else:
                    response = self._session.post(
                        url,
                        headers=self._headers(),
                        json=body,
                        timeout=HUBSPOT_TIMEOUT,
                        allow_redirects=False,
                    )
            except (requests.Timeout, requests.ConnectionError) as exc:
                error = f"hubspot: {type(exc).__name__}"
                if tries >= self.max_tries:
                    return None, error
                logging.warning(f"hubspot: {type(exc).__name__}, waiting "
                                f"{self.retry_wait} s (try {tries} of {self.max_tries})")
                self._sleep(self.retry_wait)
                continue
            except requests.RequestException as exc:
                return None, f"hubspot: {type(exc).__name__}"

            if response.status_code in HUBSPOT_RETRY_STATUSES:
                error = self._http_error(response)
                if tries >= self.max_tries:
                    return None, error
                logging.warning(f"{error}, waiting {self.retry_wait} s "
                                f"(try {tries} of {self.max_tries})")
                self._sleep(self.retry_wait)
                continue

            if 200 <= response.status_code < 300:
                return self._decode(response)

            return None, self._http_error(response)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._api_key}"}

    @staticmethod
    def _http_error(response) -> str:
        """HTTP code and, when the body says it cleanly, the category. Never the message."""

        error = f"hubspot: HTTP {response.status_code}"
        category = _category(response)
        if category:
            error = f"{error} {category}"
        return error

    @staticmethod
    def _decode(response) -> tuple[object | None, str | None]:
        try:
            return json.loads(response.text), None
        except (json.JSONDecodeError, TypeError):
            return None, "hubspot: reply is not JSON"

    def _wait_for_a_slot(self) -> None:
        """At most per_second attempts in any second, counting every attempt made so far."""

        while True:
            now = self._clock()
            self._attempts = [attempt for attempt in self._attempts
                              if now - attempt < WINDOW_SECONDS]
            if len(self._attempts) < self.per_second:
                break
            wait = WINDOW_SECONDS - (now - self._attempts[0])
            self._sleep(max(wait, 0))
        self._attempts.append(self._clock())


def _category(response) -> str | None:
    """The error category, only when it looks like one, and never the message beside it."""

    try:
        payload = json.loads(response.text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    category = payload.get("category")
    if isinstance(category, str) and CATEGORY_PATTERN.fullmatch(category):
        return category
    return None
