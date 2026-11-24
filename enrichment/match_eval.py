from collections.abc import Container

RATE_NAMES = (
    "strong_found",
    "possible_found",
    "right_matches",
    "not_fit_passed_over",
    "strong_right",
    "strong_exact",
    "rank_first",
    "rank_first_two",
    "rank_first_three",
)

FOUND_FITS = ("strong_fit", "possible_fit")


def empty_stats() -> dict:
    """One block of counts, with the same shape overall and for one expert."""

    stats = {name: {"count": 0, "total": 0} for name in RATE_NAMES}
    stats["unchecked_predictions"] = 0
    return stats


def find_position(predictions: list[dict], expert: str, apart: Container = (),
                  skip_apart: bool = False) -> int | None:
    """Where the expert appears in a case's ranked predictions, best first, or None.

    With skip_apart, an entry marked apart, or an expert named in apart, is left out before the
    positions are counted, so it takes no rank place.
    """

    ranked = predictions
    if skip_apart:
        ranked = [
            entry for entry in predictions
            if entry.get("apart") is not True and entry["expert"] not in apart
        ]
    for position, entry in enumerate(ranked):
        if entry["expert"] == expert:
            return position
    return None


def add_prediction(stats: dict, judged_fit: str, predicted_fit: str, position: int | None,
                   count_rank: bool = True) -> None:
    """Count one predicted, judged expert: right matches, strong predictions, and rank."""

    stats["right_matches"]["total"] += 1
    if judged_fit in FOUND_FITS:
        stats["right_matches"]["count"] += 1

    if predicted_fit == "strong_fit":
        stats["strong_right"]["total"] += 1
        stats["strong_exact"]["total"] += 1
        if judged_fit in FOUND_FITS:
            stats["strong_right"]["count"] += 1
        if judged_fit == "strong_fit":
            stats["strong_exact"]["count"] += 1

    if judged_fit not in FOUND_FITS or not count_rank:
        return

    stats["rank_first"]["total"] += 1
    stats["rank_first_two"]["total"] += 1
    stats["rank_first_three"]["total"] += 1
    if position == 0:
        stats["rank_first"]["count"] += 1
    if position is not None and position < 2:
        stats["rank_first_two"]["count"] += 1
    if position is not None and position < 3:
        stats["rank_first_three"]["count"] += 1


def evaluate(cases: list[dict], predictions: dict[str, list[dict]],
             unknown: dict[str, list[str]] | None = None, apart: Container = ()) -> dict:
    """Score predictions against the judged answer key, overall and per expert.

    Only (case, expert) pairs that were judged count in a rate. A prediction for an expert who was
    never judged for that case is reported separately as unchecked. An expert listed in unknown for
    a case could not be scored by the engine, so that judged pair counts in no rate either. Entries
    marked apart, and experts named in apart, are skipped when a rank position is counted; an apart
    expert's own pair counts in no rank. Old callers pass no unknown and no apart and get exactly
    the old numbers.
    """

    per_expert: dict[str, dict] = {}

    for case in cases:
        judged = case.get("judged") or {}
        predicted = predictions.get(case["url"], [])
        unscored = set((unknown or {}).get(case["url"], []))

        for expert, fit in judged.items():
            if expert in unscored:
                continue
            stats = per_expert.setdefault(expert, empty_stats())
            position = find_position(predicted, expert)
            rank_position = find_position(predicted, expert, apart, skip_apart=True)

            if fit == "strong_fit":
                stats["strong_found"]["total"] += 1
                if position is not None:
                    stats["strong_found"]["count"] += 1
            elif fit == "possible_fit":
                stats["possible_found"]["total"] += 1
                if position is not None:
                    stats["possible_found"]["count"] += 1
            elif fit == "not_fit":
                stats["not_fit_passed_over"]["total"] += 1
                if position is None:
                    stats["not_fit_passed_over"]["count"] += 1

            if position is not None:
                add_prediction(stats, fit, predicted[position]["fit"], rank_position,
                               count_rank=expert not in apart)

        for entry in predicted:
            if entry["expert"] in judged:
                continue
            stats = per_expert.setdefault(entry["expert"], empty_stats())
            stats["unchecked_predictions"] += 1

    overall = empty_stats()
    for stats in per_expert.values():
        for name in RATE_NAMES:
            overall[name]["count"] += stats[name]["count"]
            overall[name]["total"] += stats[name]["total"]
        overall["unchecked_predictions"] += stats["unchecked_predictions"]

    cases_with_no_prediction = 0
    total_predictions = 0
    for case in cases:
        predicted = predictions.get(case["url"], [])
        total_predictions += len(predicted)
        if not predicted:
            cases_with_no_prediction += 1
    overall["cases_with_no_prediction"] = cases_with_no_prediction
    overall["average_predictions"] = total_predictions / len(cases) if cases else None

    for stats in list(per_expert.values()) + [overall]:
        add_rates(stats)

    return {"cases": len(cases), "overall": overall, "per_expert": per_expert}


def add_rates(stats: dict) -> None:
    """A rate is None when its denominator is zero."""

    for name in RATE_NAMES:
        entry = stats[name]
        entry["rate"] = entry["count"] / entry["total"] if entry["total"] else None


def rate_text(entry: dict) -> str:
    """Counts next to the rate, so a small sample is always visible."""

    if entry["rate"] is None:
        return f"{entry['count']}/{entry['total']} (no rate)"
    return f"{entry['count']}/{entry['total']} ({entry['rate'] * 100:.1f}%)"


def average_text(value: float | None) -> str:
    if value is None:
        return "no cases"
    return f"{value:.2f}"


def stats_text(stats: dict) -> str:
    parts = [f"{name} {rate_text(stats[name])}" for name in RATE_NAMES]
    if "cases_with_no_prediction" in stats:
        parts.append(f"cases_with_no_prediction {stats['cases_with_no_prediction']}")
        parts.append(f"average_predictions {average_text(stats['average_predictions'])}")
    parts.append(f"unchecked {stats['unchecked_predictions']}")
    return ", ".join(parts)


def format_report(result: dict) -> str:
    """Plain text report: every rate next to its counts, overall and per expert."""

    lines = [f"Cases: {result['cases']}", f"overall: {stats_text(result['overall'])}"]
    for expert in sorted(result["per_expert"]):
        lines.append(f"{expert}: {stats_text(result['per_expert'][expert])}")
    return "\n".join(lines)
