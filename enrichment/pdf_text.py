import base64
import html
import logging
import time

import requests
from mistralai.client import Mistral
from mistralai.client.errors import SDKError

from enrichment.budget import MonthBudget
from enrichment.config import (
    DOWNLOAD_TIMEOUT,
    ENOUGH_REAL_PAGES,
    ESTIMATED_OCR_COST,
    LOCAL_OCR_PROVIDER,
    LOCAL_OCR_TIMEOUT,
    LOCAL_OCR_URL,
    MAX_TEXT_CHARS,
    MIN_REAL_PAGE_SHARE,
    MISTRAL_API_KEY,
    MISTRAL_OCR_COST_PER_PAGE,
    MISTRAL_OCR_MODEL,
    NATIVE_TEXT_WAIT_DETAIL_MS,
    OCR_BUSY_WAITS,
    SCAN_NOT_READ_ERROR,
)
from enrichment.local_ocr import LocalOcrClient, read_pdf
from enrichment.native_text import PAGE_END, extract_native_text
from enrichment.native_text_runner import read_native_text, reader_failed
from enrichment.page_text import is_real_page
from enrichment.steps import NO_STEPS, NoSteps, elapsed_ms, now_utc

# extract_native_text stays importable from here, so callers and tests written for the old
# layout keep working
__all__ = [
    "cap_text",
    "clean_text",
    "download_pdf",
    "extract_native_text",
    "get_mistral_client",
    "get_ocr_client",
    "get_pdf_text",
    "is_ocr_busy",
    "native_detail",
    "needs_ocr",
    "ocr_pdf",
    "strip_wrapper",
]


def download_pdf(url: str) -> tuple[bytes | None, str | None]:
    """Download a file. Returns (bytes, None) on success, (None, error message) on failure."""
    
    try:
        response = requests.get(url, timeout=DOWNLOAD_TIMEOUT)
        response.raise_for_status()  # Raise an error for bad responses

        return (response.content, None)
    except requests.RequestException as e:
        logging.error(f"Error downloading PDF from {url}: {e}")
        return (None, str(e))

def strip_wrapper(pdf_bytes: bytes) -> tuple[bytes | None, str | None]:
    """Strip the wrapper from a PDF file. Returns (stripped bytes, None)"""
    
    # Placeholder for actual stripping logic
    position = pdf_bytes.find(b"%PDF-")
    if position == -1:
        return (None, "no %PDF marker found")
    cleaned_pdf = pdf_bytes[position:]

    return (cleaned_pdf, None)

def needs_ocr(text: str, page_count: int) -> bool:
    """True when the text layer is not the document: too few of its pages hold real text.

    The text is what extract_native_text gives, every page ends with PAGE_END. Single pages are
    counted, never an average: stamps on every page of a scan can add up to a lot of text.
    """

    if not text.strip() or page_count < 1:
        return True

    real_pages = 0
    for page in text.split(PAGE_END):
        if is_real_page(page):
            real_pages += 1

    if real_pages >= ENOUGH_REAL_PAGES:
        return False
    return real_pages / page_count < MIN_REAL_PAGE_SHARE

def cap_text(text: str, max_chars: int) -> str:
    """Cap the text to a maximum number of characters."""
    
    if len(text) > max_chars:
        head = int(max_chars * 0.7)
        tail = max_chars - head
        return text[:head] + text[-tail:]
    return text

def is_ocr_busy(error: Exception) -> bool:
    """True only when Mistral refused the OCR call with HTTP 503 because it is overloaded.

    A message that merely contains "503" is not enough; the SDK error carries the real status.
    """

    return isinstance(error, SDKError) and error.status_code == 503


def ocr_pdf(client: Mistral, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
    """Perform OCR on a PDF file using Mistral. Returns (text, pages billed, None) or (None, 0, error message).

    This is the one paid call that may be repeated: an overloaded reader (HTTP 503) gets one try per
    OCR_BUSY_WAITS entry after a pause, then one final try. No other error is ever repeated.
    """

    encoded = base64.b64encode(pdf_bytes).decode("ascii")
    document_url = f"data:application/pdf;base64,{encoded}"

    attempts = len(OCR_BUSY_WAITS) + 1
    for attempt in range(attempts):
        try:
            response = client.ocr.process(
                model=MISTRAL_OCR_MODEL,
                document={"type": "document_url", "document_url": document_url},
            )

            text = ""
            for page in response.pages:
                text += (page.markdown or "") + "\n"

            # Mistral bills per processed page and reports the count, it does not report a price
            pages = len(response.pages)
            if response.usage_info and response.usage_info.pages_processed:
                pages = response.usage_info.pages_processed

            return (html.unescape(text), pages, None)

        except Exception as e:
            wait = OCR_BUSY_WAITS[attempt] if attempt < len(OCR_BUSY_WAITS) else None
            if wait is None or not is_ocr_busy(e):
                logging.error(f"Error during OCR request: {e}")
                return (None, 0, str(e))
            logging.warning(f"OCR reader is busy, waiting {wait} s and asking again")
            time.sleep(wait)

    return (None, 0, "ocr: OCR reader stayed busy after every wait")

def get_mistral_client() -> Mistral:
    client = Mistral(api_key=MISTRAL_API_KEY)
    # The SDK builds its sub-clients lazily on first attribute access, without a lock. Build the OCR one
    # here, on the main thread, so the worker threads only read it after the threads start.
    ocr_client = client.ocr
    logging.debug(f"Mistral OCR client ready: {type(ocr_client).__name__}")
    return client


def get_ocr_client(backend: str):
    """The reader a scan is sent to: Mistral, or our own service. A bad setting crashes loudly."""

    if backend == "mistral":
        return get_mistral_client()
    if backend == "local":
        return LocalOcrClient(LOCAL_OCR_URL, LOCAL_OCR_TIMEOUT)
    raise ValueError(f"ocr: unknown OCR_BACKEND {backend!r}")

def native_detail(page_count: int, text: str, waited_ms: int) -> str:
    """The step detail: pages, chars, and the wait when the row sat behind other PDFs."""

    detail = f"{page_count} pages, {len(text):,} chars"
    if waited_ms >= NATIVE_TEXT_WAIT_DETAIL_MS:
        detail += f", waited {waited_ms / 1000:.1f} s"
    return detail


def clean_text(text: str) -> str:
    """Text that can be sent anywhere. A PDF can hold half of a two part character (a surrogate).

    Such text cannot be encoded, so the AI call would crash on it. Two halves that belong together
    become the real character, a lone half becomes the usual replacement character.
    """

    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def get_pdf_text(client: Mistral | LocalOcrClient, url: str, steps=NO_STEPS, no_ocr: bool = False,
                 month: MonthBudget | None = None) -> dict:
    """Get text from a PDF URL. Always returns {"text", "source", "error", "cost", "reservation"}.

    The download step covers the download and the wrapper strip. Every step is recorded when it
    ends, so a killed run still shows the paid work it finished. With no_ocr, a document that only
    OCR could read fails at the ocr: step for free instead of paying, because the claims filter says
    it is unlikely to fit. A native error that is not a scan, such as a timeout, stays a native:
    error as it does today.

    An OCR call reserves its estimate before it starts. The reservation is settled in the same
    transaction as the ocr step. A caller that records no steps (NoSteps) gets the reservation back
    and must settle it with the tool cost it writes. A local OCR call is free: it makes no
    reservation and records cost 0.0.
    """

    started = time.monotonic()
    started_at = now_utc()
    pdf_bytes, error = download_pdf(url)
    if error:
        steps.record("download", "failed", started_at, elapsed_ms(started), 0.0, f"download: {error}")
        return {"text": "", "source": "", "error": f"download: {error}", "cost": 0.0,
                "reservation": None}

    clean_bytes, error = strip_wrapper(pdf_bytes)
    if error:
        steps.record("download", "failed", started_at, elapsed_ms(started), 0.0, f"strip: {error}")
        return {"text": "", "source": "", "error": f"strip: {error}", "cost": 0.0,
                "reservation": None}
    size_kb = f"{len(pdf_bytes) / 1024:,.0f} KB"
    steps.record("download", "ok", started_at, elapsed_ms(started), 0.0, size_kb)

    started_at = now_utc()
    text, page_count, native_error, waited_ms, run_ms = read_native_text(clean_bytes)
    if native_error:
        steps.record("native_text", "failed", started_at, run_ms, 0.0, f"native: {native_error}")
        if not reader_failed(native_error):
            return {"text": "", "source": "", "error": f"native: {native_error}", "cost": 0.0,
                    "reservation": None}
        logging.warning(f"native: {native_error}, reading the PDF as a scan")
    else:
        steps.record("native_text", "ok", started_at, run_ms, 0.0, native_detail(page_count, text, waited_ms))

    source = "native"
    cost = 0.0
    if native_error or needs_ocr(text, page_count):
        if no_ocr:
            steps.record("ocr", "skipped", now_utc(), 0, 0.0, "scan not read")
            return {"text": "", "source": "", "error": SCAN_NOT_READ_ERROR, "cost": 0.0,
                    "reservation": None}
        local = isinstance(client, LocalOcrClient)
        reservation = None
        if not local and month is not None:
            reservation, budget_error = month.reserve(ESTIMATED_OCR_COST, "ocr")
            if budget_error:
                steps.record("ocr", "failed", now_utc(), 0, 0.0, budget_error)
                if budget_error.startswith("budget:"):
                    steps.budget_stopped = True
                return {"text": "", "source": "", "error": budget_error, "cost": 0.0,
                        "reservation": None}
        started = time.monotonic()
        started_at = now_utc()
        if local:
            ocr_text, pages, meta, error = read_pdf(client, clean_bytes)
        else:
            ocr_text, pages, error = ocr_pdf(client, clean_bytes)
        if error:
            if native_error:
                error = f"{error} (native: {native_error})"
            steps.record("ocr", "failed", started_at, elapsed_ms(started), 0.0, f"ocr: {error}",
                         meta={"provider": LOCAL_OCR_PROVIDER} if local else None,
                         reservation=reservation)
            if reservation and steps.last_failed and month is not None:
                month.settle(reservation, recorded=False)
            return {"text": "", "source": "", "error": f"ocr: {error}", "cost": 0.0,
                    "reservation": reservation if isinstance(steps, NoSteps) else None}
        if local:
            # Our server costs nothing per page, so no reservation is made and the step costs 0.0
            cost = 0.0
            looped_pages = int(meta.get("looped_pages") or 0)
            detail = f"{pages} pages, {len(ocr_text):,} chars, local"
            if looped_pages > 0:
                detail += f", {looped_pages} looped pages"
            steps.record("ocr", "ok", started_at, elapsed_ms(started), cost, detail,
                         meta={"provider": LOCAL_OCR_PROVIDER})
        else:
            cost = pages * MISTRAL_OCR_COST_PER_PAGE
            steps.record("ocr", "ok", started_at, elapsed_ms(started), cost,
                         f"{pages} pages, {len(ocr_text):,} chars", reservation=reservation)
            if reservation and steps.last_failed and month is not None:
                month.settle(reservation, recorded=False)
        text = ocr_text
        source = "ocr"
        if isinstance(steps, NoSteps):
            return {"text": cap_text(clean_text(text), MAX_TEXT_CHARS), "source": source,
                    "error": None, "cost": cost, "reservation": reservation}
    else:
        text = text.replace(PAGE_END, "\n")

    return {"text": cap_text(clean_text(text), MAX_TEXT_CHARS), "source": source, "error": None,
            "cost": cost, "reservation": None}