RATE_NAMES = (
    "strong_found",
    "possible_found",
    "right_matches",
    "not_fit_passed_over",
    "rank_first",
    "rank_first_three",
)

FOUND_FITS = ("strong_fit", "possible_fit")


def empty_stats() -> dict:
    """One block of counts, with the same shape overall and for one expert."""

    stats = {name: {"count": 0, "total": 0} for name in RATE_NAMES}
    stats["unchecked_predictions"] = 0
    return stats


def find_position(predictions: list[dict], expert: str) -> int | None:
    """Where the expert appears in a case's ranked predictions, best first, or None."""

    for position, entry in enumerate(predictions):
        if entry["expert"] == expert:
            return position
    return None


def add_prediction(stats: dict, fit: str, position: int) -> None:
    """Count one predicted, judged expert: right matches, and rank when it is a fit."""

    stats["right_matches"]["total"] += 1
    if fit not in FOUND_FITS:
        return

    stats["right_matches"]["count"] += 1
    stats["rank_first"]["total"] += 1
    stats["rank_first_three"]["total"] += 1
    if position == 0:
        stats["rank_first"]["count"] += 1
    if position < 3:
        stats["rank_first_three"]["count"] += 1


def evaluate(cases: list[dict], predictions: dict[str, list[dict]]) -> dict:
    """Score predictions against the judged answer key, overall and per expert.

    Only (case, expert) pairs that were judged count in a rate. A prediction for an expert who was
    never judged for that case is reported separately as unchecked.
    """

    per_expert: dict[str, dict] = {}

    for case in cases:
        judged = case.get("judged") or {}
        predicted = predictions.get(case["url"], [])

        for expert, fit in judged.items():
            stats = per_expert.setdefault(expert, empty_stats())
            position = find_position(predicted, expert)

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
                add_prediction(stats, fit, position)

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


def stats_text(stats: dict) -> str:
    parts = [f"{name} {rate_text(stats[name])}" for name in RATE_NAMES]
    parts.append(f"unchecked {stats['unchecked_predictions']}")
    return ", ".join(parts)


def format_report(result: dict) -> str:
    """Plain text report: every rate next to its counts, overall and per expert."""

    lines = [f"Cases: {result['cases']}", f"overall: {stats_text(result['overall'])}"]
    for expert in sorted(result["per_expert"]):
        lines.append(f"{expert}: {stats_text(result['per_expert'][expert])}")
    return "\n".join(lines)
