"""Who of our experts covers a screened category: the rules, groups and experts, and the cases they cover."""

import logging

from psycopg_pool import ConnectionPool

from enrichment.config import EXPERT_TITLES_PATH, SPECIALTY_GROUPS_PATH
from enrichment.screening_experts import load_title_rules
from enrichment.screening_report import covered_experts, load_groups
from enrichment.screening_run import load_screening_prompts
from enrichment.screening_store import load_screenings, load_usable_experts


def load_staff(pool: ConnectionPool, groups: list[dict]) -> tuple[dict | None, str | None]:
    """Everything needed to name an expert for a specialty: the title rules, the groups and the experts."""

    rules, error = load_title_rules(EXPERT_TITLES_PATH)
    if error:
        return None, error
    experts, error = load_usable_experts(pool)
    if error:
        return None, error
    if not experts:
        return None, "hubspot: no experts in the HubSpot copy, run hubspot_tool.py copy first"
    logging.info(f"{len(experts)} experts may be named")
    return {"rules": rules, "groups": groups, "experts": experts}, None


def load_covered_experts(pool: ConnectionPool, category: str,
                         decision: str = "PRIORITY") -> tuple[dict | None, str | None]:
    """{radar link: experts} of a category's cases with this decision that one of our experts covers.

    An expert is given as the matchmaker knows them: the prompt keys if there are any, else the name.
    """

    prompts, error = load_screening_prompts(category)
    if error:
        return None, error
    groups, error = load_groups(SPECIALTY_GROUPS_PATH, category)
    if error:
        return None, error
    entries, error = load_screenings(pool, category)
    if error:
        return None, error
    staff, error = load_staff(pool, groups)
    if error:
        return None, error
    current = [entry for entry in entries if entry["version"] == prompts["version"]]

    keys_by_name = {}
    for expert in staff["experts"]:
        if expert["prompts"]:
            keys_by_name[expert["name"]] = expert["prompts"]
    covered = {}
    for link, names in covered_experts(current, staff, decision).items():
        keys = []
        for name in names:
            keys.extend(keys_by_name.get(name, [name]))
        covered[link] = keys
    return covered, None
