import logging

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.budget import DELETE_RESERVATION_SQL
from enrichment.email_lookup import name_key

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

SAVE_CHECK_PAIR_SQL = (
    "INSERT INTO match_checks (url, expert, version, seed, band, p0, p1, p2) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (url, expert, version) DO NOTHING"
)

LOAD_CHECK_PAIRS_SQL = (
    "SELECT url, expert, band, p0, p1, p2 FROM match_checks "
    "WHERE version = %s AND seed = %s ORDER BY band, expert, url"
)

LOAD_USABLE_URLS_SQL = (
    "SELECT url FROM extracts WHERE source = 'native' "
    "UNION SELECT url FROM ocr_texts"
)

LOAD_OCR_TEXT_SQL = (
    "UPDATE ocr_texts SET used_at = now() WHERE url = %s RETURNING url, cost, text"
)

SAVE_OCR_TEXT_SQL = (
    "INSERT INTO ocr_texts (url, text, cost) VALUES (%s, %s, %s) "
    "ON CONFLICT (url) DO UPDATE SET text = EXCLUDED.text, cost = EXCLUDED.cost, used_at = now()"
)

LOAD_MATCH_SQL = (
    "SELECT url, version, matches, dropped, cost, provider, tokens_in, tokens_out, "
    "tokens_reasoning, seconds, raw FROM matches WHERE url = %s AND version = %s"
)

SAVE_MATCH_SQL = (
    "INSERT INTO matches (url, version, matches, dropped, cost, provider, tokens_in, tokens_out, "
    "tokens_reasoning, seconds, raw) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (url, version) DO UPDATE SET "
    "matches = EXCLUDED.matches, dropped = EXCLUDED.dropped, cost = EXCLUDED.cost, "
    "provider = EXCLUDED.provider, tokens_in = EXCLUDED.tokens_in, "
    "tokens_out = EXCLUDED.tokens_out, tokens_reasoning = EXCLUDED.tokens_reasoning, "
    "seconds = EXCLUDED.seconds, raw = EXCLUDED.raw"
)

LOAD_READING_SQL = (
    "SELECT url, version, reading, cost, provider, tokens_in, tokens_out, "
    "tokens_reasoning, seconds, source FROM readings WHERE url = %s AND version = %s"
)

SAVE_READING_SQL = (
    "INSERT INTO readings (url, version, reading, cost, provider, tokens_in, tokens_out, "
    "tokens_reasoning, seconds, source) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (url, version) DO UPDATE SET "
    "reading = EXCLUDED.reading, cost = EXCLUDED.cost, provider = EXCLUDED.provider, "
    "tokens_in = EXCLUDED.tokens_in, tokens_out = EXCLUDED.tokens_out, "
    "tokens_reasoning = EXCLUDED.tokens_reasoning, seconds = EXCLUDED.seconds, "
    "source = EXCLUDED.source"
)

SAVE_READING_LOOKUP_SQL = (
    "INSERT INTO reading_lookups "
    "(url, first_name, last_name, search_query, email, email_source, email_check) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (url, first_name, last_name) DO UPDATE SET "
    "search_query = EXCLUDED.search_query, email = EXCLUDED.email, "
    "email_source = EXCLUDED.email_source, email_check = EXCLUDED.email_check "
    "WHERE reading_lookups.email IS NULL OR reading_lookups.email = ''"
)

LOAD_READING_LOOKUPS_SQL = (
    "SELECT first_name, last_name, search_query, email, email_source, email_check "
    "FROM reading_lookups WHERE url = %s ORDER BY first_name, last_name"
)

LOAD_ATTORNEYS_SQL = "SELECT url, expert, extract FROM extracts ORDER BY url, expert"

LOAD_EXTRACTS_OF_URL_SQL = "SELECT extract FROM extracts WHERE url = %s ORDER BY expert"

# The match plan reads every selected link in one query per kind, never one query per row.
LOAD_READINGS_OF_URLS_SQL = (
    "SELECT url, version, reading, cost, provider, tokens_in, tokens_out, tokens_reasoning, "
    "seconds, source FROM readings WHERE url = ANY(%s) AND version = %s"
)

LOAD_MATCHES_OF_URLS_SQL = (
    "SELECT url, version, matches, dropped, cost, provider, tokens_in, tokens_out, "
    "tokens_reasoning, seconds, raw FROM matches WHERE url = ANY(%s) AND version = %s"
)

LOAD_EXTRACTS_OF_URLS_SQL = (
    "SELECT url, expert, prompt_version, source, cost, email_lookup, extract "
    "FROM extracts WHERE url = ANY(%s) ORDER BY url, expert"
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


def match_entry(row: tuple) -> dict:
    """Row from matches in the shape the matchmaker tool reads."""

    return {
        "url": row[0],
        "version": row[1],
        "matches": row[2],
        "dropped": row[3],
        "cost": float(row[4]) if row[4] is not None else 0.0,
        "provider": row[5] or "",
        "tokens_in": int(row[6] or 0),
        "tokens_out": int(row[7] or 0),
        "tokens_reasoning": int(row[8] or 0),
        "seconds": float(row[9]) if row[9] is not None else 0.0,
        "raw": row[10],
    }


def load_extracts_of_url(pool: ConnectionPool, url: str) -> tuple[list[dict] | None, str | None]:
    """Every extract saved for one url, any expert. Returns (extracts, None) or (None, "db: ...")."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_EXTRACTS_OF_URL_SQL, (url.strip(),)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load extracts of url: {exc}"

    extracts = []
    for row in rows:
        extracts.append(row[0])
    return extracts, None


def load_match(pool: ConnectionPool, url: str, version: str) -> tuple[dict | None, str | None]:
    """Returns (entry, None) on a hit, (None, None) on a miss, (None, "db: ...") on a database error."""

    try:
        with pool.connection() as conn:
            row = conn.execute(LOAD_MATCH_SQL, (url.strip(), version)).fetchone()
    except psycopg.Error as exc:
        return None, f"db: load match: {exc}"

    if row is None:
        return None, None

    return match_entry(row), None


def save_match(pool: ConnectionPool, entry: dict) -> tuple[bool | None, str | None]:
    """Insert or replace the matchmaker answer for (url, version). Returns (True, None) or (None, "db: ...")."""

    values = (
        entry["url"].strip(),
        entry["version"],
        Jsonb(entry["matches"]),
        Jsonb(entry["dropped"]),
        entry.get("cost", 0.0),
        entry.get("provider", ""),
        entry.get("tokens_in", 0),
        entry.get("tokens_out", 0),
        entry.get("tokens_reasoning", 0),
        entry.get("seconds", 0.0),
        Jsonb(entry["raw"]) if entry.get("raw") is not None else None,
    )

    try:
        with pool.connection() as conn:
            conn.execute(SAVE_MATCH_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: save match: {exc}"
    return True, None


def reading_entry(row: tuple) -> dict:
    """Row from readings in the shape the read command and the summaries report use."""

    return {
        "url": row[0],
        "version": row[1],
        "reading": row[2],
        "cost": float(row[3]) if row[3] is not None else 0.0,
        "provider": row[4] or "",
        "tokens_in": int(row[5] or 0),
        "tokens_out": int(row[6] or 0),
        "tokens_reasoning": int(row[7] or 0),
        "seconds": float(row[8]) if row[8] is not None else 0.0,
        "source": row[9],
    }


def load_reading(pool: ConnectionPool, url: str, version: str) -> tuple[dict | None, str | None]:
    """Returns (entry, None) on a hit, (None, None) on a miss, (None, "db: ...") on an error."""

    try:
        with pool.connection() as conn:
            row = conn.execute(LOAD_READING_SQL, (url.strip(), version)).fetchone()
    except psycopg.Error as exc:
        return None, f"db: load reading: {exc}"

    if row is None:
        return None, None

    return reading_entry(row), None


def save_reading(pool: ConnectionPool, entry: dict) -> tuple[bool | None, str | None]:
    """Insert or replace the reading for (url, version). Returns (True, None) or (None, "db: ...")."""

    values = (
        entry["url"].strip(),
        entry["version"],
        Jsonb(entry["reading"]),
        entry.get("cost", 0.0),
        entry.get("provider", ""),
        entry.get("tokens_in", 0),
        entry.get("tokens_out", 0),
        entry.get("tokens_reasoning", 0),
        entry.get("seconds", 0.0),
        entry.get("source"),
    )

    try:
        with pool.connection() as conn:
            conn.execute(SAVE_READING_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: save reading: {exc}"
    return True, None


def save_reading_lookups(pool: ConnectionPool, url: str,
                         attorneys: list[dict]) -> tuple[bool | None, str | None]:
    """Remember the reading rows' email answers, one per attorney that was asked.

    Every attorney with a search_query and a usable name key is saved, found or not. A row already
    there with an email is never replaced by one without. Returns (True, None) or (None, "db: ...").
    """

    values = []
    for attorney in attorneys:
        key = name_key(attorney)
        if key is None or not attorney.get("search_query"):
            continue
        values.append((
            url.strip(),
            key[0],
            key[1],
            attorney.get("search_query") or "",
            attorney.get("email") or "",
            attorney.get("email_source") or "",
            attorney.get("email_check") or "",
        ))

    if not values:
        return True, None

    try:
        with pool.connection() as conn, conn.cursor() as cursor:
            cursor.executemany(SAVE_READING_LOOKUP_SQL, values)
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: save reading lookups: {exc}"
    return True, None


def load_reading_lookups(pool: ConnectionPool, url: str) -> tuple[dict | None, str | None]:
    """The reading rows' email answers for one complaint, in the shape known_from_saved gives.

    Returns ({name key: saved fields}, None) on a hit or a miss, (None, "db: ...") on an error.
    """

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_READING_LOOKUPS_SQL, (url.strip(),)).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load reading lookups: {exc}"

    known = {}
    for row in rows:
        known[(row[0], row[1])] = {
            "email": row[3] or "",
            "search_query": row[2] or "",
            "email_source": row[4] or "",
            "email_check": row[5] or "",
        }
    return known, None


def load_attorney_rows(pool: ConnectionPool) -> tuple[list[tuple] | None, str | None]:
    """Every saved extract as (url, expert, extract), for a free comparison. Nothing is marked used."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_ATTORNEYS_SQL).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load attorney rows: {exc}"
    return rows, None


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


RECORD_TOOL_COST_SQL = "INSERT INTO tool_costs (tool, cost, ok) VALUES (%s, %s, %s)"


def record_tool_cost(pool: ConnectionPool, tool: str, cost: float, ok: bool,
                     reservation: int | None = None) -> tuple[bool | None, str | None]:
    """Remember what a paid call outside a run cost, and settle its reservation in the same commit.

    Returns (True, None) or (None, "db: ..."). A failed write leaves the reservation held, and the
    caller marks it unresolved. A call that cost nothing still releases its reservation.
    """

    if cost <= 0 and not reservation:
        return (True, None)
    try:
        with pool.connection() as conn:
            if cost > 0:
                conn.execute(RECORD_TOOL_COST_SQL, (tool, cost, ok))
            if reservation:
                conn.execute(DELETE_RESERVATION_SQL, (reservation,))
    except (psycopg.Error, PoolTimeout) as exc:
        logging.warning(f"db: {tool} cost ${cost:.4f} not recorded: {type(exc).__name__}")
        return None, f"db: {tool} cost not recorded: {type(exc).__name__}"
    return (True, None)


def save_check_pairs(pool: ConnectionPool, pairs: list[dict], version: str,
                     seed: int) -> tuple[bool | None, str | None]:
    """Store the chosen pairs before the first paid call. An existing pair is left as it is.

    Returns (True, None) or (None, "db: ...").
    """

    values = []
    for pair in pairs:
        values.append((
            pair["url"].strip(),
            pair["expert"],
            version,
            seed,
            pair["band"],
            pair["p0"],
            pair["p1"],
            pair["p2"],
        ))

    if not values:
        return True, None

    try:
        with pool.connection() as conn, conn.cursor() as cursor:
            cursor.executemany(SAVE_CHECK_PAIR_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: save check pairs: {exc}"
    return True, None


def load_check_pairs(pool: ConnectionPool, version: str,
                     seed: int) -> tuple[list[dict] | None, str | None]:
    """The stored pairs of one Jev version and check seed, or (None, "db: ...")."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_CHECK_PAIRS_SQL, (version, seed)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load check pairs: {exc}"

    pairs = []
    for row in rows:
        pairs.append({
            "url": row[0],
            "expert": row[1],
            "band": row[2],
            "p0": float(row[3]),
            "p1": float(row[4]),
            "p2": float(row[5]),
        })
    return pairs, None


def load_usable_urls(pool: ConnectionPool) -> tuple[set | None, str | None]:
    """Urls whose text costs nothing to get: a native answer, or the OCR text is stored."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_USABLE_URLS_SQL).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load usable urls: {exc}"
    return {row[0] for row in rows}, None


def stripped_urls(urls: list[str]) -> list[str]:
    """The links as the store holds them, so a cell with spaces is the same entry."""

    values = []
    for url in urls:
        values.append(str(url).strip())
    return values


def load_readings_of_urls(pool: ConnectionPool, urls: list[str],
                          version: str) -> tuple[dict | None, str | None]:
    """The stored reading of every link at this version, by url. A missing one is absent.

    Returns ({"url": entry, ...}, None) or (None, "db: ..."). A miss is not an error.
    """

    values = stripped_urls(urls)
    if not values:
        return {}, None
    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_READINGS_OF_URLS_SQL, (values, version)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load readings of urls: {exc}"

    readings = {}
    for row in rows:
        entry = reading_entry(row)
        readings[entry["url"]] = entry
    return readings, None


def load_matches_of_urls(pool: ConnectionPool, urls: list[str],
                         version: str) -> tuple[dict | None, str | None]:
    """The stored match of every link at this version, by url. A missing one is absent."""

    values = stripped_urls(urls)
    if not values:
        return {}, None
    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_MATCHES_OF_URLS_SQL, (values, version)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load matches of urls: {exc}"

    matches = {}
    for row in rows:
        entry = match_entry(row)
        matches[entry["url"]] = entry
    return matches, None


def load_extracts_of_urls(pool: ConnectionPool, urls: list[str]) -> tuple[dict | None, str | None]:
    """The saved answers of every link, any expert, grouped by url. A missing link is absent."""

    values = stripped_urls(urls)
    if not values:
        return {}, None
    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_EXTRACTS_OF_URLS_SQL, (values,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: load extracts of urls: {exc}"

    extracts = {}
    for row in rows:
        entry = extract_entry(row)
        extracts.setdefault(entry["url"], []).append(entry)
    return extracts, None
