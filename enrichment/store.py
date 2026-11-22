import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

LOAD_EXTRACT_SQL = (
    "UPDATE extracts SET used_at = now() WHERE expert = %s AND url = %s "
    "RETURNING url, expert, prompt_version, source, cost, email_lookup, extract"
)

SAVE_EXTRACT_SQL = (
    "INSERT INTO extracts (expert, url, prompt_version, source, cost, email_lookup, extract) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (expert, url) DO UPDATE SET "
    "prompt_version = EXCLUDED.prompt_version, source = EXCLUDED.source, cost = EXCLUDED.cost, "
    "email_lookup = EXCLUDED.email_lookup, extract = EXCLUDED.extract, used_at = now()"
)

PEEK_EXTRACT_SQL = (
    "SELECT url, expert, prompt_version, source, cost, email_lookup, extract "
    "FROM extracts WHERE expert = %s AND url = %s"
)

LOAD_OCR_TEXT_SQL = (
    "UPDATE ocr_texts SET used_at = now() WHERE url = %s RETURNING url, cost, text"
)

SAVE_OCR_TEXT_SQL = (
    "INSERT INTO ocr_texts (url, text, cost) VALUES (%s, %s, %s) "
    "ON CONFLICT (url) DO UPDATE SET text = EXCLUDED.text, cost = EXCLUDED.cost, used_at = now()"
)


def extract_entry(row: tuple) -> dict:
    """Row from extracts in the same shape the JSON cache used."""

    return {
        "url": row[0],
        "expert": row[1],
        "prompt_version": row[2],
        "source": row[3],
        "cost": float(row[4]) if row[4] is not None else 0.0,
        "email_lookup": True if row[5] is None else row[5],
        "extract": row[6],
    }


def load_extract(pool: ConnectionPool, expert: str, url: str) -> tuple[dict | None, str | None]:
    """Returns (entry, None) on a hit, (None, None) on a miss, (None, "db: ...") on a database error.

    The entry has the same shape cache.py returns. A hit marks the entry as used now.
    """

    try:
        with pool.connection() as conn:
            row = conn.execute(LOAD_EXTRACT_SQL, (expert, url.strip())).fetchone()
    except psycopg.Error as exc:
        return None, f"db: load extract: {exc}"

    if row is None:
        return None, None

    return extract_entry(row), None


def peek_extract(pool: ConnectionPool, expert: str, url: str) -> tuple[dict | None, str | None]:
    """Read an entry without marking it as used. For the free plan, a dry run must not write.

    Returns (entry, None) on a hit, (None, None) on a miss, (None, "db: ...") on a database error.
    """

    try:
        with pool.connection() as conn:
            row = conn.execute(PEEK_EXTRACT_SQL, (expert, url.strip())).fetchone()
    except psycopg.Error as exc:
        return None, f"db: peek extract: {exc}"

    if row is None:
        return None, None

    return extract_entry(row), None


def save_extract(pool: ConnectionPool, entry: dict) -> tuple[bool | None, str | None]:
    """Insert or replace the entry for (expert, url). Returns (True, None) or (None, "db: ...")."""

    values = (
        entry["expert"],
        entry["url"].strip(),
        entry.get("prompt_version"),
        entry.get("source"),
        entry.get("cost", 0.0),
        entry.get("email_lookup", True),
        Jsonb(entry["extract"]),
    )

    try:
        with pool.connection() as conn:
            conn.execute(SAVE_EXTRACT_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: save extract: {exc}"
    return True, None


def load_ocr_text(pool: ConnectionPool, url: str) -> tuple[dict | None, str | None]:
    """Returns (entry, None) on a hit, (None, None) on a miss, (None, "db: ...") on a database error.

    The entry is the same {"url", "cost", "text"} shape cache.py keeps. A hit marks it as used now.
    """

    try:
        with pool.connection() as conn:
            row = conn.execute(LOAD_OCR_TEXT_SQL, (url.strip(),)).fetchone()
    except psycopg.Error as exc:
        return None, f"db: load OCR text: {exc}"

    if row is None:
        return None, None

    entry = {"url": row[0], "cost": float(row[1]) if row[1] is not None else 0.0, "text": row[2]}
    return entry, None


def save_ocr_text(pool: ConnectionPool, url: str, text: str, cost: float) -> tuple[bool | None, str | None]:
    """Insert or replace the OCR text for url. Returns (True, None) or (None, "db: ...")."""

    try:
        with pool.connection() as conn:
            conn.execute(SAVE_OCR_TEXT_SQL, (url.strip(), text, cost))
    except psycopg.Error as exc:
        return None, f"db: save OCR text: {exc}"
    return True, None
