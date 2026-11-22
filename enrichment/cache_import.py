import json
import logging
import os

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

INSERT_EXTRACT_SQL = (
    "INSERT INTO extracts (expert, url, prompt_version, source, cost, email_lookup, extract) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (expert, url) DO NOTHING"
)

INSERT_OCR_TEXT_SQL = (
    "INSERT INTO ocr_texts (url, text, cost) VALUES (%s, %s, %s) ON CONFLICT (url) DO NOTHING"
)


def entry_from_cache_file(data: dict) -> tuple[dict | None, str | None]:
    """Map one extract JSON entry to the extracts table row shape.

    Old entries lack cost, email_lookup or prompt_version: a missing cost is 0.0, a missing
    email_lookup means the lookup was on, and a missing prompt_version cannot be trusted so it
    stays None.
    """

    if not isinstance(data, dict):
        return None, "parse: cache entry is not an object"

    url = data.get("url")
    expert = data.get("expert")
    if not url or not expert:
        return None, "parse: cache entry has no url or expert"

    row = {
        "url": url.strip(),
        "expert": expert,
        "prompt_version": data.get("prompt_version"),
        "source": data.get("source"),
        "cost": data.get("cost", 0.0),
        "email_lookup": data.get("email_lookup", True),
        "extract": data.get("extract"),
    }
    return row, None


def ocr_entry_from_cache_file(data: dict) -> tuple[dict | None, str | None]:
    """Map one OCR JSON entry to the ocr_texts table row shape."""

    if not isinstance(data, dict):
        return None, "parse: OCR cache entry is not an object"

    url = data.get("url")
    if not url:
        return None, "parse: OCR cache entry has no url"

    row = {"url": url.strip(), "cost": data.get("cost", 0.0), "text": data.get("text")}
    return row, None


def json_files(folder: str) -> tuple[list[str] | None, str | None]:
    """Every .json file directly inside folder, sorted. A missing folder is empty, not an error."""

    if not os.path.isdir(folder):
        return [], None

    try:
        names = sorted(os.listdir(folder))
    except OSError as exc:
        return None, f"parse: list {folder}: {exc}"

    return [os.path.join(folder, name) for name in names if name.endswith(".json")], None


def read_json(path: str) -> tuple[dict | None, str | None]:
    """Parse one cache file. Returns (data, None) or (None, "parse: ...")."""

    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"parse: read {path}: {exc}"


def insert_extract(pool: ConnectionPool, row: dict) -> tuple[bool | None, str | None]:
    values = (
        row["expert"],
        row["url"],
        row["prompt_version"],
        row["source"],
        row["cost"],
        row["email_lookup"],
        Jsonb(row["extract"]),
    )
    try:
        with pool.connection() as conn:
            conn.execute(INSERT_EXTRACT_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: import extract: {exc}"
    return True, None


def insert_ocr_text(pool: ConnectionPool, row: dict) -> tuple[bool | None, str | None]:
    values = (row["url"], row["text"], row["cost"])
    try:
        with pool.connection() as conn:
            conn.execute(INSERT_OCR_TEXT_SQL, values)
    except psycopg.Error as exc:
        return None, f"db: import OCR text: {exc}"
    return True, None


def import_cache(pool: ConnectionPool, cache_dir: str) -> tuple[dict | None, str | None]:
    """Copy the JSON cache into PostgreSQL once. Existing rows are left alone, so a second run changes nothing.

    Returns ({"extracts": n, "ocr_texts": m, "skipped": k}, None). A file that cannot be read or mapped
    is logged and counted as skipped, it does not stop the import.
    """

    counts = {"extracts": 0, "ocr_texts": 0, "skipped": 0}

    paths, error = json_files(cache_dir)
    if error:
        return None, error
    for path in paths:
        data, error = read_json(path)
        if error:
            logging.warning(f"skipped {path}: {error}")
            counts["skipped"] += 1
            continue
        row, error = entry_from_cache_file(data)
        if error:
            logging.warning(f"skipped {path}: {error}")
            counts["skipped"] += 1
            continue
        _, error = insert_extract(pool, row)
        if error:
            return None, error
        counts["extracts"] += 1

    paths, error = json_files(os.path.join(cache_dir, "ocr"))
    if error:
        return None, error
    for path in paths:
        data, error = read_json(path)
        if error:
            logging.warning(f"skipped {path}: {error}")
            counts["skipped"] += 1
            continue
        row, error = ocr_entry_from_cache_file(data)
        if error:
            logging.warning(f"skipped {path}: {error}")
            counts["skipped"] += 1
            continue
        _, error = insert_ocr_text(pool, row)
        if error:
            return None, error
        counts["ocr_texts"] += 1

    return counts, None
