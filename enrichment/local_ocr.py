"""Client of our own PaddleOCR-VL service.

The service is free per page, so a call that never reached it (connection refused) or that found
it busy may be repeated. A paid call's one-attempt rule does not apply here. A timeout is never
repeated: the service may still be reading the document, and a second ask would read it twice.
"""

import html
import logging
import time

import requests

from enrichment.config import (
    LOCAL_OCR_BUSY_WAITS,
    LOCAL_OCR_HEALTH_TIMEOUT,
    LOCAL_OCR_PROVIDER,
    LOCAL_OCR_UNREACHABLE_WAITS,
)

MAX_ERROR_TEXT = 200


class LocalOcrClient:
    """The settings of one service. Nothing is sent in the constructor."""

    def __init__(self, base_url: str, timeout: int):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout


def parse_ocr_reply(data: dict) -> tuple[str | None, int, dict, str | None]:
    """The service's JSON body -> (text, pages, meta, error). Pure."""

    pages = data.get("pages")
    if not pages:
        return (None, 0, {}, "local reply has no pages")
    text = html.unescape("\n".join(pages))
    if not text.strip():
        return (None, 0, {}, "local OCR returned no text")
    meta = {
        "provider": LOCAL_OCR_PROVIDER,
        "looped_pages": data.get("looped_pages", 0),
        "seconds": data.get("seconds", 0.0),
    }
    return (text, data.get("page_count", len(pages)), meta, None)


def read_pdf(client: LocalOcrClient, pdf_bytes: bytes) -> tuple[str | None, int, dict, str | None]:
    """Read one PDF over HTTP. Returns (text, pages, meta, error)."""

    url = f"{client.base_url}/ocr"
    connection_attempt = 0
    busy_attempt = 0
    while True:
        try:
            response = requests.post(
                url, data=pdf_bytes, headers={"Content-Type": "application/pdf"},
                timeout=client.timeout,
            )
        except requests.Timeout:
            return (None, 0, {}, f"local OCR timed out after {client.timeout} s")
        except requests.ConnectionError:
            connection_attempt += 1
            if connection_attempt > len(LOCAL_OCR_UNREACHABLE_WAITS):
                return (None, 0, {}, f"local OCR service not reachable at {client.base_url}")
            wait = LOCAL_OCR_UNREACHABLE_WAITS[connection_attempt - 1]
            logging.warning(f"local OCR service not reachable, waiting {wait} s and asking again")
            time.sleep(wait)
            continue
        except requests.RequestException as exc:
            return (None, 0, {}, f"local OCR failed: {exc}")

        if response.status_code == 503:
            busy_attempt += 1
            if busy_attempt > len(LOCAL_OCR_BUSY_WAITS):
                return (None, 0, {}, "local OCR service stayed busy")
            wait = LOCAL_OCR_BUSY_WAITS[busy_attempt - 1]
            logging.warning(f"local OCR service is busy, waiting {wait} s and asking again")
            time.sleep(wait)
            continue
        if response.status_code != 200:
            return (None, 0, {},
                    f"local OCR answered {response.status_code}: {response.text[:MAX_ERROR_TEXT]}")
        try:
            data = response.json()
        except ValueError as exc:
            return (None, 0, {}, f"local OCR answered no JSON: {exc}")
        return parse_ocr_reply(data)


def check_health(client: LocalOcrClient) -> str | None:
    """None when the service is ready, else why it is not. One quick GET, never repeated."""

    url = f"{client.base_url}/health"
    try:
        response = requests.get(url, timeout=LOCAL_OCR_HEALTH_TIMEOUT)
    except requests.RequestException as exc:
        return f"local OCR health check failed: {exc}"
    data = None
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code != 200:
        detail = data.get("error") if isinstance(data, dict) else response.text[:MAX_ERROR_TEXT]
        return f"local OCR service is not ready at {client.base_url}: {detail or 'not ready'}"
    if not isinstance(data, dict):
        return f"local OCR health reply is not JSON at {client.base_url}"
    if not data.get("ok"):
        error = data.get("error") or "not ready"
        return f"local OCR service is not ready at {client.base_url}: {error}"
    return None
