import hashlib

from psycopg_pool import ConnectionPool

from enrichment.config import JEV_MAX_MATCHES, MATCH_APART
from enrichment.jev_match import predictions_from_scores
from enrichment.match_eval import average_text, evaluate, rate_text
from enrichment.store import load_match

FIT_THRESHOLDS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
STRONG_THRESHOLDS = (0.3, 0.5, 0.7)
HALVES = ("even", "odd")


def case_half(url: str) -> str:
    """A case goes to the even or odd half by the last hex digit of its url's sha256."""

    last = hashlib.sha256(url.encode()).hexdigest()[-1]
    return "even" if int(last, 16) % 2 == 0 else "odd"


def split_halves(cases: list[dict]) -> tuple[list[dict], list[dict]]:
    even = [case for case in cases if case_half(case["url"]) == "even"]
    odd = [case for case in cases if case_half(case["url"]) == "odd"]
    return even, odd


def metrics(cases: list[dict], entries: dict[str, dict], fit_threshold: float,
            strong_threshold: float, max_matches: int) -> dict:
    """The six numbers for one half at one threshold pair."""

    predictions = {}
    unknown = {}
    for case in cases:
        url = case["url"]
        raw = entries.get(url) or {}
        predictions[url] = predictions_from_scores(
            raw.get("scores") or {}, fit_threshold, strong_threshold, max_matches, MATCH_APART,
        )
        unknown[url] = list(raw.get("unknown") or [])

    overall = evaluate(cases, predictions, unknown, MATCH_APART)["overall"]
    return {
        "cases": len(cases),
        "strong_found": rate_text(overall["strong_found"]),
        "possible_found": rate_text(overall["possible_found"]),
        "right_matches": rate_text(overall["right_matches"]),
        "strong_right": rate_text(overall["strong_right"]),
        "predictions_per_case": average_text(overall["average_predictions"]),
    }


def threshold_table(cases: list[dict], entries: dict[str, dict],
                    max_matches: int = JEV_MAX_MATCHES) -> dict:
    """Every fit and strong threshold, scored on both halves. The program chooses no threshold."""

    answered = [case for case in cases if case["url"] in entries]
    even, odd = split_halves(answered)

    rows = []
    for fit_threshold in FIT_THRESHOLDS:
        for strong_threshold in STRONG_THRESHOLDS:
            rows.append({
                "fit": fit_threshold,
                "strong": strong_threshold,
                "even": metrics(even, entries, fit_threshold, strong_threshold, max_matches),
                "odd": metrics(odd, entries, fit_threshold, strong_threshold, max_matches),
            })

    return {
        "cases": len(answered),
        "even_cases": len(even),
        "odd_cases": len(odd),
        "rows": rows,
    }


def half_text(metrics_for_half: dict) -> str:
    return (
        f"strong_found {metrics_for_half['strong_found']}, "
        f"possible_found {metrics_for_half['possible_found']}, "
        f"right_matches {metrics_for_half['right_matches']}, "
        f"strong_right {metrics_for_half['strong_right']}, "
        f"predictions_per_case {metrics_for_half['predictions_per_case']}"
    )


def format_threshold_table(table: dict) -> str:
    """One line per threshold pair, the even and odd halves side by side."""

    lines = [
        f"cases {table['cases']} (even {table['even_cases']}, odd {table['odd_cases']})",
        "fit strong | even | odd",
    ]
    for row in table["rows"]:
        lines.append(
            f"{row['fit']:.1f} {row['strong']:.1f} | "
            f"even: {half_text(row['even'])} | "
            f"odd: {half_text(row['odd'])}"
        )
    return "\n".join(lines)


def load_jev_entries(pool: ConnectionPool, sample: list[dict],
                     version: str) -> tuple[dict[str, dict] | None, str | None]:
    """Read the stored probabilities for every answered case. Nothing is called."""

    entries = {}
    for case in sample:
        entry, error = load_match(pool, case["url"], version)
        if error:
            return None, error
        if entry is not None:
            entries[case["url"]] = entry.get("raw") or {}
    return entries, None
