import base64
import html
import logging
import time

import requests
from mistralai.client import Mistral

from enrichment.config import (
    DOWNLOAD_TIMEOUT,
    MAX_TEXT_CHARS,
    MIN_CHARS_PER_PAGE,
    MISTRAL_API_KEY,
    MISTRAL_OCR_COST_PER_PAGE,
    MISTRAL_OCR_MODEL,
    NATIVE_TEXT_WAIT_DETAIL_MS,
)
from enrichment.native_text import extract_native_text
from enrichment.native_text_runner import read_native_text
from enrichment.steps import NO_STEPS, elapsed_ms, now_utc

# extract_native_text stays importable from here, so callers and tests written for the old
# layout keep working
__all__ = [
    "cap_text",
    "download_pdf",
    "extract_native_text",
    "get_mistral_client",
    "get_pdf_text",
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
    """Determine if OCR is needed based on the extracted text and page count."""
    
    # If no text was extracted or the page count is low, assume OCR is needed
    if not text.strip() or page_count < 1:
        return True
    
    # Count only visible characters. Scans can carry a filing stamp padded with hundreds of spaces per page.
    visible_chars = len("".join(text.split()))
    chars_per_page = visible_chars / page_count
    if chars_per_page < MIN_CHARS_PER_PAGE:
        return True
    
    return False

def cap_text(text: str, max_chars: int) -> str:
    """Cap the text to a maximum number of characters."""
    
    if len(text) > max_chars:
        head = int(max_chars * 0.7)
        tail = max_chars - head
        return text[:head] + text[-tail:]
    return text

def ocr_pdf(client: Mistral, pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
    """Perform OCR on a PDF file using Mistral. Returns (text, pages billed, None) or (None, 0, error message)."""
    
    encoded = base64.b64encode(pdf_bytes).decode("ascii")
    document_url = f"data:application/pdf;base64,{encoded}"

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
        logging.error(f"Error during OCR request: {e}")
        return (None, 0, str(e))

def get_mistral_client() -> Mistral:
    client = Mistral(api_key=MISTRAL_API_KEY)
    # The SDK builds its sub-clients lazily on first attribute access, without a lock. Build the OCR one
    # here, on the main thread, so the worker threads only read it after the threads start.
    ocr_client = client.ocr
    logging.debug(f"Mistral OCR client ready: {type(ocr_client).__name__}")
    return client

def native_detail(page_count: int, text: str, waited_ms: int) -> str:
    """The step detail: pages, chars, and the wait when the row sat behind other PDFs."""

    detail = f"{page_count} pages, {len(text):,} chars"
    if waited_ms >= NATIVE_TEXT_WAIT_DETAIL_MS:
        detail += f", waited {waited_ms / 1000:.1f} s"
    return detail


def get_pdf_text(client: Mistral, url: str, steps=NO_STEPS) -> dict:
    """Get text from a PDF URL. Always returns {"text", "source", "error", "cost"}.

    The download step covers the download and the wrapper strip. Every step is recorded when it
    ends, so a killed run still shows the paid work it finished.
    """

    started = time.monotonic()
    started_at = now_utc()
    pdf_bytes, error = download_pdf(url)
    if error:
        steps.record("download", "failed", started_at, elapsed_ms(started), 0.0, f"download: {error}")
        return {"text": "", "source": "", "error": f"download: {error}", "cost": 0.0}

    clean_bytes, error = strip_wrapper(pdf_bytes)
    if error:
        steps.record("download", "failed", started_at, elapsed_ms(started), 0.0, f"strip: {error}")
        return {"text": "", "source": "", "error": f"strip: {error}", "cost": 0.0}
    size_kb = f"{len(pdf_bytes) / 1024:,.0f} KB"
    steps.record("download", "ok", started_at, elapsed_ms(started), 0.0, size_kb)

    started_at = now_utc()
    text, page_count, error, waited_ms, run_ms = read_native_text(clean_bytes)
    if error:
        steps.record("native_text", "failed", started_at, run_ms, 0.0, f"native: {error}")
        return {"text": "", "source": "", "error": f"native: {error}", "cost": 0.0}
    steps.record("native_text", "ok", started_at, run_ms, 0.0, native_detail(page_count, text, waited_ms))

    source = "native"
    cost = 0.0
    if needs_ocr(text, page_count):
        started = time.monotonic()
        started_at = now_utc()
        ocr_text, pages, error = ocr_pdf(client, clean_bytes)
        if error:
            steps.record("ocr", "failed", started_at, elapsed_ms(started), 0.0, f"ocr: {error}")
            return {"text": "", "source": "", "error": f"ocr: {error}", "cost": 0.0}
        cost = pages * MISTRAL_OCR_COST_PER_PAGE
        steps.record("ocr", "ok", started_at, elapsed_ms(started), cost,
                     f"{pages} pages, {len(ocr_text):,} chars")
        text = ocr_text
        source = "ocr"

    return {"text": cap_text(text, MAX_TEXT_CHARS), "source": source, "error": None, "cost": cost}