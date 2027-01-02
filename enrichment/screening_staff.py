"""Who of our experts covers a screened category: the rules, groups and experts, and the cases they cover."""

import logging

from psycopg_pool import ConnectionPool

from enrichment.config import EXPERT_TITLES_PATH, SPECIALTY_GROUPS_PATH
from enrichment.screening_experts import load_title_rules
from enrichment.screening_report import (
    covered_experts,
    entry_decision,
    load_groups,
)
from enrichment.screening_run import load_screening_prompts
from enrichment.screening_store import load_screenings, load_usable_experts
from enrichment.spec_fields import screened_specialty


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


def load_screened_cases(pool: ConnectionPool, category: str,
                        decision: str = "PRIORITY") -> tuple[dict | None, str | None]:
    """{radar link: {"experts", "specialty"}} of a category's cases with this decision.

    The experts are those of ours who cover the case, as the matchmaker knows them: the prompt keys if
    there are any, else the name. The specialty is the expert the case needs, whether we have one or not.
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
    covered = covered_experts(current, staff, decision)
    cases = {}
    for entry in current:
        if entry_decision(entry) != decision:
            continue
        keys = []
        for name in covered.get(entry["radar_link"], []):
            keys.extend(keys_by_name.get(name, [name]))
        cases[entry["radar_link"]] = {"experts": keys, "specialty": screened_specialty(entry["result"], groups)}
    return cases, None
