"""Screening results -> the case table and the shortlist of specialties. Pure, but for load_groups."""

import json
import re

from enrichment.config import COMPLAINT_LINK_COLUMN

HELD = "HELD FOR REVIEW"
DECISION_ORDER = ("PRIORITY", "REVIEW", HELD, "SKIP")
MAX_EXAMPLES = 3
MAX_NAMES = 10

CASE_COLUMNS = [
    "decision", "case_name", "radar_link", "complaint_link", "sheet_row", "sample_kind",
    "primary_specialty", "primary_experience", "primary_question",
    "secondary_specialty", "secondary_experience", "secondary_question",
    "disputed_question", "supporting_case_fact", "documented_amount_usd", "amount_basis",
    "other_stakes_signal", "record_to_check", "reason", "flags",
    "case_type", "claims", "industry", "summary",
]
SHORTLIST_COLUMNS = [
    "specialty", "priority_cases", "pattern", "as_primary", "as_secondary",
    "questions", "strongest_stakes", "example_cases", "names_used",
]


def load_groups(path: str, category: str) -> tuple[list[dict] | None, str | None]:
    """One category's names that mean one specialty: [{"group": str, "words": [str]}], the first match wins.

    The file holds a list per category, because a word that means one specialty in one category
    means another elsewhere. A category with no list has no groups.
    """

    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get(category, []), None
    except (OSError, json.JSONDecodeError) as e:
        return None, f"read: {path}: {e}"


def plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def specialty_group(specialty: str, groups: list[dict]) -> str:
    """The shared name of a specialty, or its own name when no group knows it."""

    name = plain(specialty)
    for group in groups:
        for word in group["words"]:
            if word in name:
                return group["group"]
    return " ".join(specialty.split())


def entry_decision(entry: dict) -> str:
    if entry["status"] == "held":
        return HELD
    return entry["result"]["decision"]


def decision_counts(entries: list[dict]) -> dict:
    counts = {decision: 0 for decision in DECISION_ORDER}
    for entry in entries:
        counts[entry_decision(entry)] += 1
    return counts


def case_rows(entries: list[dict]) -> list[dict]:
    """One row per case, PRIORITY first, in sheet order within a decision."""

    rows = []
    for entry in sorted(entries, key=lambda item: DECISION_ORDER.index(entry_decision(item))):
        source = entry["row"]
        result = entry["result"] or {"reason": entry["error"]}
        primary = result.get("primary_expert") or {}
        secondary = result.get("secondary_expert") or {}
        values = {
            "decision": entry_decision(entry),
            "case_name": source.get("Case Name"),
            "radar_link": entry["radar_link"],
            "complaint_link": source.get(COMPLAINT_LINK_COLUMN),
            "sheet_row": source.get("row_index"),
            "sample_kind": entry["kind"],
            "primary_specialty": primary.get("specialty"),
            "primary_experience": primary.get("relevant_experience"),
            "primary_question": primary.get("question_to_evaluate"),
            "secondary_specialty": secondary.get("specialty"),
            "secondary_experience": secondary.get("relevant_experience"),
            "secondary_question": secondary.get("question_to_evaluate"),
            "flags": "; ".join(entry["flags"]),
            "case_type": source.get("Case Type"),
            "claims": source.get("Claims"),
            "industry": source.get("Industry"),
            "summary": source.get("Summary"),
        }
        row = {}
        for column in CASE_COLUMNS:
            value = values[column] if column in values else result.get(column)
            row[column] = "" if value is None else value
        rows.append(row)
    return rows


def add_once(texts: list[str], text: str) -> None:
    if plain(text) not in [plain(known) for known in texts]:
        texts.append(text)


def stakes_text(result: dict) -> str:
    parts = []
    if result["documented_amount_usd"] is not None:
        amount = f"${result['documented_amount_usd']:,}"
        if result["amount_basis"]:
            amount += f" ({result['amount_basis']})"
        parts.append(amount)
    if result["other_stakes_signal"]:
        parts.append(result["other_stakes_signal"])
    return "; ".join(parts)


def names_text(names: list[list]) -> str:
    """The names the model used, most used first, at most MAX_NAMES: a sheet cell holds 50,000 characters."""

    ordered = sorted(names, key=lambda name: -name[1])
    shown = [name for name, _count in ordered[:MAX_NAMES]]
    if len(ordered) > MAX_NAMES:
        shown.append(f"and {len(ordered) - MAX_NAMES} more")
    return "; ".join(shown)


def shortlist_rows(entries: list[dict], groups: list[dict]) -> list[dict]:
    """PRIORITY cases by specialty, the most supported first.

    A case counts once for a specialty however often it names it, and the cases with the largest
    documented amounts are the examples. REVIEW, SKIP and held results are never counted.
    """

    specialties = {}
    for entry in entries:
        if entry_decision(entry) != "PRIORITY":
            continue
        for role in ("primary", "secondary"):
            expert = entry["result"][f"{role}_expert"]
            if expert is None:
                continue
            group = specialty_group(expert["specialty"], groups)
            found = specialties.setdefault(plain(group), {
                "name": group, "cases": {}, "primary": set(), "secondary": set(), "questions": [], "names": {},
            })
            found["cases"][entry["radar_link"]] = entry["result"]
            found[role].add(entry["radar_link"])
            add_once(found["questions"], expert["question_to_evaluate"])
            name = " ".join(expert["specialty"].split())
            known = found["names"].setdefault(plain(name), [name, 0])
            known[1] += 1

    rows = []
    for found in specialties.values():
        cases = sorted(found["cases"].values(), key=lambda result: -(result["documented_amount_usd"] or 0))
        stakes = []
        for result in cases:
            text = stakes_text(result)
            if text:
                add_once(stakes, text)
        examples = [f"{result['case_name']}: {result['radar_link']}" for result in cases[:MAX_EXAMPLES]]
        rows.append({
            "specialty": found["name"],
            "priority_cases": len(cases),
            "pattern": "recurring" if len(cases) > 1 else "one-off",
            "as_primary": len(found["primary"]),
            "as_secondary": len(found["secondary"]),
            "questions": "\n".join(found["questions"][:MAX_EXAMPLES]),
            "strongest_stakes": "\n".join(stakes[:MAX_EXAMPLES]),
            "example_cases": "\n".join(examples),
            "names_used": names_text(list(found["names"].values())),
        })
    rows.sort(key=lambda row: (-row["priority_cases"], row["specialty"]))
    return rows
