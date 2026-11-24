from psycopg_pool import ConnectionPool

from enrichment.config import MATCH_APART
from enrichment.jev_match import predictions_from_scores
from enrichment.match_baseline import MIN_SCORE, TOP, predict
from enrichment.match_eval import evaluate, format_report
from enrichment.store import load_match


def format_compare_report(deepseek_result: dict, jev_result: dict,
                          baseline_result: dict) -> str:
    """The two engines and the baseline, one report under the other."""

    lines = [
        "DeepSeek:",
        format_report(deepseek_result),
        "Jev:",
        format_report(jev_result),
        "Baseline:",
        format_report(baseline_result),
    ]
    return "\n".join(lines)


def compare_engines(pool: ConnectionPool, sample: list[dict], deepseek_version: str,
                    jev_version: str, profiles: dict, fit_threshold: float,
                    strong_threshold: float, max_matches: int) -> tuple[dict | None, str | None]:
    """Score both engines and the baseline on the cases both engines have already answered.

    Nothing is called. The DeepSeek answer is its stored match list; the Jev answer is always
    made from the stored probabilities at the given thresholds.
    """

    shared = []
    deepseek_predictions = {}
    jev_predictions = {}
    jev_unknown = {}

    for case in sample:
        deepseek_entry, error = load_match(pool, case["url"], deepseek_version)
        if error:
            return None, error
        jev_entry, error = load_match(pool, case["url"], jev_version)
        if error:
            return None, error

        if deepseek_entry is None or jev_entry is None:
            continue

        url = case["url"]
        shared.append(case)
        deepseek_predictions[url] = deepseek_entry.get("matches") or []
        raw = jev_entry.get("raw") or {}
        jev_predictions[url] = predictions_from_scores(
            raw.get("scores") or {}, fit_threshold, strong_threshold, max_matches, MATCH_APART,
        )
        jev_unknown[url] = list(raw.get("unknown") or [])

    baseline_predictions = {
        case["url"]: predict(case, profiles, MIN_SCORE, TOP) for case in shared
    }

    deepseek_result = evaluate(shared, deepseek_predictions, apart=MATCH_APART)
    jev_result = evaluate(shared, jev_predictions, jev_unknown, MATCH_APART)
    baseline_result = evaluate(shared, baseline_predictions, apart=MATCH_APART)

    return {
        "cases": len(shared),
        "deepseek": deepseek_result,
        "jev": jev_result,
        "baseline": baseline_result,
        "report": format_compare_report(deepseek_result, jev_result, baseline_result),
    }, None
