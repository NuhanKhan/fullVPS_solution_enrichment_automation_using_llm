"""Which of our own experts a screened specialty points to, by job title. Pure, but for load_title_rules.

A title says an expert works in the right specialty, not that the expert would take the case, so
the names are suggestions. No AI call is made.
"""

import json

from enrichment.screening_text import plain, specialty_group

MAX_EXPERTS_SHOWN = 3


def load_title_rules(path: str) -> tuple[list[dict] | None, str | None]:
    """[{"needs": [...], "not": [...], "titles": [...]}]: a specialty that holds a word of needs and
    none of not is covered by an expert whose title holds a word of titles, the closest word first.
    A rule may also have "not_titles": an expert whose title holds one of those is passed over."""

    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, json.JSONDecodeError) as e:
        return None, f"read: {path}: {e}"


def has_word(word: str, text: str) -> bool:
    """Whether a word of the text starts with it, so "lending" is not found in "blending"."""

    return f" {word}" in f" {plain(text)}"


def expert_name(first: str | None, last: str | None, email: str | None) -> str:
    """The name to show. HubSpot holds some contacts with the email, or the last name twice, as the name."""

    first = " ".join((first or "").split())
    last = " ".join((last or "").split())
    if last in first.split():
        last = ""
    return f"{first} {last}".strip() or (email or "").strip()


def searchable_title(job_title: str | None, specialty: str | None, prompt_keys: list[str]) -> str:
    """Everything that says what an expert does. The prompt keys help where the title is only "President"."""

    return " | ".join(part for part in [job_title, specialty, *prompt_keys] if part)


def title_position(titles: list[str], title: str) -> int | None:
    for position, word in enumerate(titles):
        if has_word(word, title):
            return position
    return None


def rule_applies(rule: dict, specialty: str) -> bool:
    if any(has_word(word, specialty) for word in rule["not"]):
        return False
    return any(has_word(word, specialty) for word in rule["needs"])


def find_experts(specialty: str, rules: list[dict], experts: list[dict]) -> list[str]:
    """Every expert whose title covers the specialty: retainers first, then the closest title, then by name."""

    found = {}
    for rule_number, rule in enumerate(rules):
        if not rule_applies(rule, specialty):
            continue
        for expert in experts:
            position = title_position(rule["titles"], expert["title"])
            if position is None or title_position(rule.get("not_titles", []), expert["title"]) is not None:
                continue
            order = (not expert["retainer"], rule_number, position)
            name = expert["name"]
            if name not in found or order < found[name]:
                found[name] = order
    return sorted(found, key=lambda name: (found[name], name))


def recruit_text(specialty: str) -> str:
    return f"RECRUIT: {specialty.upper()}"


def expert_cell(specialty: str, staff: dict) -> str:
    """At most three names, or the specialty to recruit for. staff holds the rules, groups and experts."""

    names = find_experts(specialty, staff["rules"], staff["experts"])
    if names:
        return "; ".join(names[:MAX_EXPERTS_SHOWN])
    return recruit_text(specialty_group(specialty, staff["groups"]))
