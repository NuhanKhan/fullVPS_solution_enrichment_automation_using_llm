"""Page text helpers for the local PaddleOCR-VL service.

Pure, standard library only: the project's tests import this file, and so does the service.
"""

import re

# One loop is a phrase of 6 to 80 characters that contains at least one letter, repeated 15 or
# more times in a row. Dot leaders and underscores have no letter, so they are never loops.
LOOP = re.compile(r"(.{6,80}?)\1{14,}")
IMAGE_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
DIV_TAG = re.compile(r"</?div\b[^>]*>", re.IGNORECASE)
TABLE_OPEN = re.compile(r"<table\b[^>]*>", re.IGNORECASE)
TABLE_CLOSE = re.compile(r"</table\s*>", re.IGNORECASE)
TABLE_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.IGNORECASE | re.DOTALL)
TABLE_CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", re.IGNORECASE | re.DOTALL)
TABLE_SECTION = re.compile(r"</?t(?:head|body|foot)\b[^>]*>", re.IGNORECASE)
WHITESPACE = re.compile(r"\s+")


def _table_rows(inner: str) -> str:
    """The rows of one table body, cells joined by bars, empty rows dropped."""

    without_sections = TABLE_SECTION.sub("", inner)
    rows = []
    for row_match in TABLE_ROW.finditer(without_sections):
        cells = []
        for cell_match in TABLE_CELL.finditer(row_match.group(1)):
            cells.append(WHITESPACE.sub(" ", cell_match.group(1)).strip())
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def tables_to_text(text: str) -> str:
    """Replace every table with its rows as plain lines, leaving all other text untouched.

    Only table tags are removed: text in angle brackets that is not a table tag, such as an
    email address, is kept exactly. Entities are not decoded here.
    """

    parts = []
    position = 0
    while True:
        open_match = TABLE_OPEN.search(text, position)
        if not open_match:
            parts.append(text[position:])
            break
        parts.append(text[position:open_match.start()])
        close_match = TABLE_CLOSE.search(text, open_match.end())
        if close_match:
            inner = text[open_match.end():close_match.start()]
            position = close_match.end()
        else:
            inner = text[open_match.end():]
            position = len(text)
        parts.append("\n" + _table_rows(inner) + "\n")
    return "".join(parts)


def prepare_page(text: str) -> str:
    """Remove image and div tags (keeping the div text), then turn tables into plain lines."""

    without_images = IMAGE_TAG.sub("", text)
    without_divs = DIV_TAG.sub("", without_images)
    return tables_to_text(without_divs)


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
    """Prepare the page, then collapse looped phrases."""

    return collapse_loops(prepare_page(text))


def build_reply(page_texts: list[str], seconds: float) -> dict:
    """The JSON body of a finished OCR call: cleaned pages and what the reading found."""

    looped_pages = 0
    for page in page_texts:
        if find_loops(prepare_page(page)) > 0:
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
