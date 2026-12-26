"""Pick a mixed pilot from a category sheet: the same number of rows of each kind. Pure."""

import hashlib
import re

KINDS = ("thin", "group_wide", "complex_compensation", "individual_wage", "termination", "other")

GROUP_WIDE = re.compile(r"class action|private attorneys general|\bpaga\b|collective action|similarly situated", re.IGNORECASE)
COMPLEX_COMPENSATION = re.compile(
    r"commission(?!er)|\bbonus|stock option|\bequity\b|deferred compensation|severance|profit.sharing|incentive (?:pay|compensation)",
    re.IGNORECASE,
)
WAGE = re.compile(r"wage and hour|fair labor standards", re.IGNORECASE)
TERMINATION = re.compile(r"terminat|\bfired\b|\bfiring\b|discharged", re.IGNORECASE)


def row_kind(row: dict) -> str:
    """The first kind that fits. A row without a summary is thin whatever its labels say."""

    summary = str(row.get("Summary") or "").strip()
    labels = f"{row.get('Case Type') or ''} {row.get('Claims') or ''}"
    if not summary:
        return "thin"
    if GROUP_WIDE.search(f"{labels} {summary}"):
        return "group_wide"
    if COMPLEX_COMPENSATION.search(summary):
        return "complex_compensation"
    if WAGE.search(labels):
        return "individual_wage"
    if TERMINATION.search(f"{labels} {summary}"):
        return "termination"
    return "other"


def sample_order(seed: int, link: str) -> str:
    return hashlib.sha256(f"{seed}{link}".encode()).hexdigest()


def pick_sample(rows: list[dict], per_kind: int, seed: int, kinds: tuple = KINDS) -> list[dict]:
    """Up to per_kind rows of each named kind in a seeded order, each with its kind added.

    The order comes from the link, so it does not depend on the sheet's order. The same filing
    under several links (an identical summary) is taken once.
    """

    ordered = []
    for row in rows:
        link = str(row.get("Radar Link") or "").strip()
        if link:
            ordered.append((sample_order(seed, link), link, row))
    ordered.sort(key=lambda item: item[:2])

    picked = {kind: [] for kind in KINDS}
    links = set()
    summaries = set()
    for _digest, link, row in ordered:
        kind = row_kind(row)
        summary = " ".join(str(row.get("Summary") or "").split())
        if kind not in kinds or len(picked[kind]) >= per_kind or link in links or (summary and summary in summaries):
            continue
        links.add(link)
        summaries.add(summary)
        picked[kind].append({**row, "kind": kind})

    sample = []
    for kind in KINDS:
        sample.extend(picked[kind])
    return sample


def kind_counts(rows: list[dict]) -> dict:
    counts = {kind: 0 for kind in KINDS}
    for row in rows:
        counts[row["kind"]] += 1
    return counts


def all_rows(rows: list[dict]) -> list[dict]:
    """Every row with a radar link, once per link, in sheet order, with no kind.

    Unlike the sample, copies of one summary under several links are all kept: each link gets its
    own result.
    """

    taken = []
    links = set()
    for row in rows:
        link = str(row.get("Radar Link") or "").strip()
        if not link or link in links:
            continue
        links.add(link)
        taken.append({**row, "kind": None})
    return taken


def results_of_tab(entries: list[dict], rows: list[dict]) -> list[dict]:
    """The stored results of the rows in this tab, in tab order, with this tab's row numbers.

    A category's results come from several sheets, and one case can be in more than one of them.
    """

    by_link = {entry["radar_link"]: entry for entry in entries}
    found = []
    for row in all_rows(rows):
        entry = by_link.get(str(row["Radar Link"]).strip())
        if entry is not None:
            found.append({**entry, "row": {**entry["row"], "row_index": row["row_index"]}})
    return found
