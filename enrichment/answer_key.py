import logging

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

KNOWN_FITS = ("strong_fit", "possible_fit", "not_fit")

LOAD_ROWS_SQL = (
    "SELECT url, expert, extract->>'expert_fit', extract->>'summary', extract->>'nature_of_suit' "
    "FROM extracts"
)


def build_cases(rows: list[tuple]) -> tuple[list[dict], int]:
    """Group extract rows by complaint url. Returns (cases, dropped).

    A row is (url, expert, fit, summary, nature_of_suit). Only a known fit is judged, because an
    expert with no saved answer for a complaint is unknown, not wrong. A case with nothing judged
    or a blank summary is dropped and counted.
    """

    by_url: dict[str, dict] = {}

    for url, expert, fit, summary, nature in rows:
        case = by_url.setdefault(url, {"url": url, "summary": None, "nature_of_suit": None, "judged": {}})

        if fit in KNOWN_FITS:
            case["judged"][expert] = fit

        if case["summary"] is None and isinstance(summary, str) and summary.strip():
            case["summary"] = summary.strip()
        if case["nature_of_suit"] is None and isinstance(nature, str) and nature.strip():
            case["nature_of_suit"] = nature.strip()

    cases = []
    dropped = 0
    for case in by_url.values():
        if not case["judged"] or not case["summary"]:
            dropped += 1
            continue
        if case["nature_of_suit"] is None:
            case["nature_of_suit"] = ""
        cases.append(case)

    cases.sort(key=lambda case: case["url"])
    return cases, dropped


def load_answer_key(pool: ConnectionPool) -> tuple[list[dict] | None, str | None]:
    """Read the extract table once and build the answer key. Returns (cases, None) or (None, "db: ...")."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_ROWS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load answer key: {exc}"

    cases, dropped = build_cases(rows)
    logging.info(f"answer key: {len(cases)} cases, dropped {dropped} without a fit or summary")
    return cases, None
