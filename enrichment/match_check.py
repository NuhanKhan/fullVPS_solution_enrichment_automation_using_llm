import hashlib

from enrichment.answer_key import fit_from_extract
from enrichment.config import MATCH_CHECK_BELOW_MIN
from enrichment.match_eval import rate_text

BANDS = ("strong", "possible", "below")
OUTCOMES = ("strong_fit", "possible_fit", "not_fit", "failed")
FIT_OUTCOMES = ("strong_fit", "possible_fit")


def pair_band(p1: float, p2: float, fit_threshold: float, strong_threshold: float,
              below_min: float = MATCH_CHECK_BELOW_MIN) -> str | None:
    """The band of one stored probability pair, or None when it is too low to check."""

    found = p1 + p2
    if p2 >= strong_threshold:
        return "strong"
    if found >= fit_threshold:
        return "possible"
    if found >= below_min:
        return "below"
    return None


def pair_digest(seed: int, band: str, expert: str, url: str) -> str:
    """The same seed, band, expert and url always give the same order."""

    return hashlib.sha256(f"{seed}{band}{expert}{url}".encode()).hexdigest()


def case_id(url: str) -> str:
    """A short id for a complaint, so a CSV line never needs the url itself."""

    return hashlib.sha256(url.encode()).hexdigest()[:12]


def empty_outcomes() -> dict:
    return {name: 0 for name in OUTCOMES}


def plan_pairs(entries: dict, judged: dict, usable: set, settings: dict) -> dict:
    """Choose the pairs to check, and count what could not be chosen.

    entries maps url to a stored Jev answer ({"scores": {expert: [p0, p1, p2]}, ...}). judged maps
    url to the experts the answer key already judged. usable is the set of urls whose text costs
    nothing to get. A pair is skipped when it is judged, when the expert has no fit field to check,
    or when the url is not usable. The rest are put in a band and chosen by a seeded hash, taking
    turns between the experts, up to per_expert per expert and the band total.
    """

    seed = settings["seed"]
    per_expert = settings["per_expert"]
    totals = settings["totals"]
    fit_threshold = settings["fit_threshold"]
    strong_threshold = settings["strong_threshold"]
    below_min = settings.get("below_min", MATCH_CHECK_BELOW_MIN)
    fit_fields = settings["fit_fields"]

    candidates = {band: [] for band in BANDS}
    cannot_check = {}
    unusable_urls = 0
    judged_pairs = 0

    for url in sorted(entries):
        if url not in usable:
            unusable_urls += 1
            continue

        raw = entries[url] or {}
        scores = raw.get("scores") or {}
        case_judged = judged.get(url) or {}

        for expert in sorted(scores):
            if expert in case_judged:
                judged_pairs += 1
                continue
            if fit_fields.get(expert) is None:
                cannot_check[expert] = cannot_check.get(expert, 0) + 1
                continue

            p0, p1, p2 = scores[expert]
            band = pair_band(p1, p2, fit_threshold, strong_threshold, below_min)
            if band is None:
                continue
            candidates[band].append({
                "url": url,
                "expert": expert,
                "band": band,
                "p0": p0,
                "p1": p1,
                "p2": p2,
                "digest": pair_digest(seed, band, expert, url),
            })

    chosen = []
    per_band_expert = {}
    for band in BANDS:
        by_expert = {}
        for candidate in candidates[band]:
            by_expert.setdefault(candidate["expert"], []).append(candidate)
        for expert_candidates in by_expert.values():
            expert_candidates.sort(key=lambda candidate: candidate["digest"])

        experts = sorted(by_expert)
        counts = {expert: 0 for expert in experts}
        total = 0
        limit = totals.get(band, 0)

        while total < limit:
            progressed = False
            for expert in experts:
                if total >= limit:
                    break
                if counts[expert] >= per_expert:
                    continue
                if not by_expert[expert]:
                    continue
                candidate = by_expert[expert].pop(0)
                chosen.append(candidate)
                counts[expert] += 1
                total += 1
                progressed = True
            if not progressed:
                break

        per_band_expert[band] = counts

    pairs = []
    for candidate in chosen:
        pairs.append({key: value for key, value in candidate.items() if key != "digest"})

    return {
        "pairs": pairs,
        "unusable_urls": unusable_urls,
        "cannot_check": cannot_check,
        "judged_pairs": judged_pairs,
        "per_band_expert": per_band_expert,
    }


def choose_pairs(entries: dict, judged: dict, usable: set, settings: dict) -> list[dict]:
    """The pairs a check would ask, in the order they were chosen."""

    return plan_pairs(entries, judged, usable, settings)["pairs"]


def fit_at_all(outcomes: dict) -> dict:
    """How many pairs in a band are a fit at all, with the failed pairs left out of the rate."""

    count = outcomes["strong_fit"] + outcomes["possible_fit"]
    total = count + outcomes["not_fit"]
    return {"count": count, "total": total, "rate": count / total if total else None}


def is_wrong(band: str, judged_fit: str) -> bool:
    """A wrong pair: a fit called not fit above, or a fit found in the below band."""

    if judged_fit == "failed":
        return False
    if band in ("strong", "possible"):
        return judged_fit == "not_fit"
    return judged_fit in FIT_OUTCOMES


def build_check_report(pairs: list[dict], extracts: dict, scales: dict) -> dict:
    """Score the stored answers of the chosen pairs. Nothing is called.

    extracts maps (url, expert) to the saved extract, or None when the pair has no answer. A pair
    with no answer, or with no fit label the expert's scale knows, is failed. Wrong pairs carry the
    expert's reason and the summary for the CSV; the printed report holds counts only.
    """

    bands = {band: {"total": 0, "outcomes": empty_outcomes()} for band in BANDS}
    per_band_expert = {band: {} for band in BANDS}
    wrong = []

    for pair in pairs:
        band = pair["band"]
        expert = pair["expert"]
        extract = extracts.get((pair["url"], expert))
        fit = None
        reason = ""
        summary = ""

        if isinstance(extract, dict):
            fit = fit_from_extract(extract, expert, scales)
            if isinstance(extract.get("fit_reason"), str):
                reason = extract["fit_reason"]
            if isinstance(extract.get("summary"), str):
                summary = extract["summary"]

        judged_fit = fit or "failed"
        bands[band]["total"] += 1
        bands[band]["outcomes"][judged_fit] += 1
        expert_counts = per_band_expert[band].setdefault(expert, empty_outcomes())
        expert_counts[judged_fit] += 1

        if is_wrong(band, judged_fit):
            wrong.append({
                "case": case_id(pair["url"]),
                "expert": expert,
                "band": band,
                "p0": pair["p0"],
                "p1": pair["p1"],
                "p2": pair["p2"],
                "judged_fit": judged_fit,
                "fit_reason": reason,
                "summary": summary,
            })

    for band in BANDS:
        bands[band]["fit_at_all"] = fit_at_all(bands[band]["outcomes"])

    return {
        "pairs": len(pairs),
        "bands": bands,
        "per_band_expert": per_band_expert,
        "wrong": wrong,
    }


def outcomes_text(outcomes: dict) -> str:
    return ", ".join(f"{name} {outcomes[name]}" for name in OUTCOMES)


def format_check_report(report: dict) -> str:
    """Plain text report: counts per band and per expert, no url and no summary."""

    lines = [f"pairs {report['pairs']}"]
    for band in BANDS:
        entry = report["bands"][band]
        lines.append(f"{band}: {outcomes_text(entry['outcomes'])}; "
                     f"fit at all {rate_text(entry['fit_at_all'])}")

    experts = set()
    for band in BANDS:
        experts.update(report["per_band_expert"][band])
    for expert in sorted(experts):
        parts = []
        for band in BANDS:
            outcomes = report["per_band_expert"][band].get(expert)
            if outcomes is not None:
                parts.append(f"{band} {outcomes_text(outcomes)}")
        lines.append(f"expert {expert}: " + "; ".join(parts))
    return "\n".join(lines)
