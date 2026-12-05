"""Page text helpers for the local PaddleOCR-VL service.

Pure, standard library only: the project's tests import this file, and so does the service.
"""

import re

# One loop is a phrase of 6 to 80 characters that contains at least one letter, repeated 15 or
# more times in a row. Dot leaders and underscores have no letter, so they are never loops.
LOOP = re.compile(r"(.{6,80}?)\1{14,}")
IMAGE_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
DIV_TAG = re.compile(r"</?div\b[^>]*>", re.IGNORECASE)


def _has_letter(phrase: str) -> bool:
    return any(character.isalpha() for character in phrase)


def find_loops(text: str) -> int:
    """How many loop runs the text holds."""

    return sum(1 for match in LOOP.finditer(text) if _has_letter(match.group(1)))


def collapse_loops(text: str) -> str:
    """Cut every loop run down to one copy of its phrase."""

    def one_copy(match: re.Match) -> str:
        phrase = match.group(1)
        if not _has_letter(phrase):
            return match.group(0)
        return phrase

    return LOOP.sub(one_copy, text)


def clean_page(text: str) -> str:
    """Remove image and div tags (keeping the div text), then collapse looped phrases."""

    without_images = IMAGE_TAG.sub("", text)
    without_divs = DIV_TAG.sub("", without_images)
    return collapse_loops(without_divs)


def build_reply(page_texts: list[str], seconds: float) -> dict:
    """The JSON body of a finished OCR call: cleaned pages and what the reading found."""

    looped_pages = 0
    for page in page_texts:
        if find_loops(page) > 0:
            looped_pages += 1
    cleaned = [clean_page(page) for page in page_texts]
    return {
        "pages": cleaned,
        "page_count": len(cleaned),
        "looped_pages": looped_pages,
        "seconds": float(seconds),
    }


def check_request(body: bytes, max_bytes: int) -> str | None:
    """None when the body is a PDF that may be read, else the reason it is refused."""

    if not body:
        return "empty body"
    if len(body) > max_bytes:
        return f"too large: {len(body)} bytes, limit {max_bytes}"
    if not body.startswith(b"%PDF-"):
        return "not a pdf"
    return None
