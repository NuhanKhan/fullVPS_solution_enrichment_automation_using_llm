import logging
import time

from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from enrichment.config import SHEETS_RETRY_WAITS


def is_rate_limited(error: Exception) -> bool:
    """True only for an HttpError that Google refused with 429."""

    if not isinstance(error, HttpError):
        return False
    if error.resp.status == 429:
        return True
    return False


def execute(request: HttpRequest) -> dict:
    """Run a Google Sheets request, waiting and retrying when Google says "too many requests".

    Only a 429 is repeated: Google refused the request and did nothing. A 5xx or a dropped
    connection may have happened after the write was done, so repeating it could write rows
    twice; those are raised at once. Sheets calls are free, so the one-attempt paid rule
    does not apply.
    """

    attempts = len(SHEETS_RETRY_WAITS)
    for number, wait in enumerate(SHEETS_RETRY_WAITS, start=1):
        try:
            return request.execute()
        except HttpError as e:
            if not is_rate_limited(e):
                raise
            logging.warning(f"sheets: rate limited, waiting {wait} s (try {number} of {attempts})")
            time.sleep(wait)

    return request.execute()
