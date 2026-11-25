"""The native text layer of a PDF, read by pypdf.

This module stays free of enrichment.config and of the database: it is imported both by the
pipeline and by the child process that reads one PDF (enrichment.native_text_worker), which gets
an environment without the secrets.
"""

import io
import logging

from pypdf import PdfReader

PAGE_END = "\f"


def extract_native_text(pdf_bytes: bytes) -> tuple[str | None, int, str | None]:
    """Extract text from a PDF file. Returns (text, page_count, None) on success, (None, 0, error message) on failure.

    Every page ends with PAGE_END, so the caller can still look at single pages.
    """

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        text = ""
        for page in reader.pages:
            page_text = (page.extract_text() or "").replace(PAGE_END, "\n")
            text += page_text + PAGE_END

        page_count = len(reader.pages)

        return (text, page_count, None)

    except Exception as e:
        logging.error(f"Error extracting text from PDF: {e}")
        return (None, 0, str(e))
