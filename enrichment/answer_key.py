import json
import logging
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

FIT_SCALES_PATH = "prompts/fit_scales.json"

SCALE_NAMES = ("strong_fit", "possible_fit", "not_fit")
DEFAULT_SCALE = {
    "field": "expert_fit",
    "strong_fit": ["strong_fit"],
    "possible_fit": ["possible_fit"],
    "not_fit": ["not_fit"],
}

LOAD_ROWS_SQL = "SELECT url, expert, extract FROM extracts"


def validate_scales(scales: object) -> tuple[dict | None, str | None]:
    """Check every scale's shape. Returns (scales, None) or (None, "scales: ...")."""

    if not isinstance(scales, dict):
        return None, "scales: the top level is not an object"

    for expert, scale in scales.items():
        if not isinstance(scale, dict):
            return None, f"scales: {expert} is not an object"

        field = scale.get("field")
        if not isinstance(field, str) or not field.strip():
            return None, f"scales: {expert} has no field"

        for name in SCALE_NAMES:
            labels = scale.get(name)
            if not isinstance(labels, list):
                return None, f"scales: {expert} has no {name} list"
            for label in labels:
                if not isinstance(label, str) or not label.strip():
                    return None, f"scales: {expert} {name} has a blank label"

    return scales, None


def load_scales(path: str = FIT_SCALES_PATH) -> tuple[dict | None, str | None]:
    """Read and validate the fit scales file. Returns (scales, None) or (None, "scales: ...")."""

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"scales: read {path}: {exc}"

    try:
        scales = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"scales: parse {path}: {exc}"

    return validate_scales(scales)


def scale_for(expert: str, scales: dict) -> dict:
    """The expert's own scale, or the shared strong_fit / possible_fit / not_fit scale."""

    return scales.get(expert, DEFAULT_SCALE)


def fit_from_extract(extract: object, expert: str, scales: dict) -> str | None:
    """The judged fit for one expert, read from the field that expert's prompt writes.

    A label that is in no list stays unknown, because the key cannot say what it means.
    """

    if not isinstance(extract, dict):
        return None

    scale = scale_for(expert, scales)
    label = extract.get(scale["field"])
    if not isinstance(label, str):
        return None

    normalized = label.strip().lower()
    for name in SCALE_NAMES:
        for allowed in scale[name]:
            if normalized == allowed.strip().lower():
                return name
    return None


def build_cases(rows: list[tuple], scales: dict) -> tuple[list[dict], int]:
    """Group extract rows by complaint url. Returns (cases, dropped).

    A row is (url, expert, extract). Only a known fit is judged, because an expert with no saved
    answer for a complaint is unknown, not wrong. A case with nothing judged or a blank summary is
    dropped and counted.
    """

    by_url: dict[str, dict] = {}

    for url, expert, extract in rows:
        case = by_url.setdefault(url, {"url": url, "summary": None, "nature_of_suit": None, "judged": {}})

        fit = fit_from_extract(extract, expert, scales)
        if fit is not None:
            case["judged"][expert] = fit

        if not isinstance(extract, dict):
            continue

        summary = extract.get("summary")
        nature = extract.get("nature_of_suit")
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


def load_answer_key(pool: ConnectionPool, scales_path: str = FIT_SCALES_PATH) -> tuple[list[dict] | None, str | None]:
    """Read the extract table once and build the answer key. Returns (cases, None) or (None, error)."""

    scales, error = load_scales(scales_path)
    if error:
        return None, error

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_ROWS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load answer key: {exc}"

    cases, dropped = build_cases(rows, scales)
    logging.info(f"answer key: {len(cases)} cases, dropped {dropped} without a fit or summary")
    return cases, None
