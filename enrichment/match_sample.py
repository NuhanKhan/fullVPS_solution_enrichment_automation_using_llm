import hashlib

FIT_NAMES = ("strong_fit", "possible_fit", "not_fit")


def case_hash(seed: int, expert: str, fit: str, url: str) -> str:
    """The same seed, expert, fit and url always give the same order, whatever the database order."""

    return hashlib.sha256(f"{seed}{expert}{fit}{url}".encode()).hexdigest()


def group_by_expert_and_fit(cases: list[dict]) -> dict[tuple[str, str], list[str]]:
    groups: dict[tuple[str, str], list[str]] = {}
    for case in cases:
        for expert, fit in (case.get("judged") or {}).items():
            groups.setdefault((expert, fit), []).append(case["url"])
    return groups


def short_experts(groups: dict[tuple[str, str], list[str]], per_expert: int) -> dict[str, dict[str, int]]:
    """Experts who have fewer than per_expert cases of some fit, with how many they have."""

    experts = sorted({expert for expert, _fit in groups})
    short = {}
    for expert in experts:
        counts = {fit: len(groups.get((expert, fit), [])) for fit in FIT_NAMES}
        if any(count < per_expert for count in counts.values()):
            short[expert] = counts
    return short


def sample_cases(cases: list[dict], per_expert: int, seed: int) -> tuple[list[dict], dict[str, dict[str, int]]]:
    """Choose up to per_expert cases of each fit for every expert, by a seeded hash.

    A case chosen for two experts is asked once. The sample never holds more than per_expert cases
    of one fit for one expert, even when a case chosen for another expert also belongs to it.
    Returns (sample, short_experts).
    """

    groups = group_by_expert_and_fit(cases)
    judged_by_url = {case["url"]: (case.get("judged") or {}) for case in cases}

    candidates = []
    for (expert, fit), urls in groups.items():
        for url in urls:
            candidates.append((case_hash(seed, expert, fit, url), expert, fit, url))
    candidates.sort()

    counts: dict[tuple[str, str], int] = {}
    chosen = set()

    for _digest, _expert, _fit, url in candidates:
        if url in chosen:
            continue
        pairs = list(judged_by_url[url].items())
        if any(counts.get(pair, 0) >= per_expert for pair in pairs):
            continue
        chosen.add(url)
        for pair in pairs:
            counts[pair] = counts.get(pair, 0) + 1

    sample = [case for case in cases if case["url"] in chosen]
    sample.sort(key=lambda case: case["url"])
    return sample, short_experts(groups, per_expert)
