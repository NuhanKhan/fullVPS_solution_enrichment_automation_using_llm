import re

from enrichment.email_lookup import needs_lookup
from enrichment.lookup_rules import DEFAULT_RULE

STATUSES = ("new", "cached", "prompt changed", "lookup owed", "no pdf")

HTTP_HOST = re.compile(r"^https?://([^/?#]*)", re.IGNORECASE)


def lookup_still_owed(cached: dict, lookup_enabled: bool, rule: dict | None) -> bool:
    """True when lookup is on and an attorney under today's rule was never tried.

    An attorney with a search_query was asked once, even if nothing was found, and is never asked again.
    The email_lookup flag is no longer consulted: entries from before a rule change still get what they are owed.
    """

    if not lookup_enabled:
        return False

    extract = cached.get("extract") or {}
    for attorney in extract.get("attorneys") or []:
        if attorney.get("search_query"):
            continue
        if needs_lookup(attorney, extract, rule or DEFAULT_RULE):
            return True
    return False


def host_of(url: str) -> str:
    """The host of an http(s) link, without user info or port. "" when there is no host.

    A regex instead of urlparse: a bad cell such as "http://[Link]/x" must not raise and stop a whole plan.
    """

    match = HTTP_HOST.match(url.strip())
    if not match:
        return ""
    authority = match.group(1).rsplit("@", 1)[-1]
    return authority.split(":", 1)[0].strip().lower()


def is_non_pdf_link(url: str, hosts: tuple) -> bool:
    """True when the link's host is one of hosts, or a subdomain of one.

    The comparison is the host name only, so a host name in a path or query string does not count.
    """

    host = host_of(url)
    if not host:
        return False
    for entry in hosts:
        entry = entry.strip().lower()
        if host == entry or host.endswith("." + entry):
            return True
    return False


def row_status(cached: dict | None, current_version: str, lookup_enabled: bool, rule: dict | None,
               url: str = "", non_pdf_hosts: tuple = ()) -> str:
    """What a run would do with one row: one of STATUSES.

    An entry without a prompt_version cannot be trusted to match the prompt, so it counts as changed.
    A new row on a host that holds no PDF is "no pdf": it still runs, fails at strip: for free, and costs nothing.
    """

    if cached is None:
        if is_non_pdf_link(url, non_pdf_hosts):
            return "no pdf"
        return "new"
    if cached.get("prompt_version") != current_version:
        return "prompt changed"
    if lookup_still_owed(cached, lookup_enabled, rule):
        return "lookup owed"
    return "cached"


def count_statuses(statuses: list[str]) -> dict:
    counts = {}
    for status in STATUSES:
        counts[status] = 0
    for status in statuses:
        counts[status] += 1
    return counts


def estimate_cost(counts: dict, prompt_change: str, cost_per_row: float) -> float:
    """Rough cost of the rows that need the LLM. Cached rows are free, owed lookups are left out (small).

    Prompt changed rows are priced unless they are kept, so a stopped or dry run shows what a redo costs.
    No pdf rows never reach a paid call, so they cost nothing.
    """

    rows = counts["new"]
    if prompt_change != "keep":
        rows += counts["prompt changed"]
    return rows * cost_per_row


def plan_message(counts: dict, current_version: str, prompt_change: str, estimate: float) -> str:
    total = 0
    for status in STATUSES:
        total += counts[status]

    message = (f"plan for prompt {current_version}: {total} rows, {counts['cached']} cached (free), "
               f"{counts['prompt changed']} prompt changed, {counts['new']} new, "
               f"{counts['lookup owed']} lookup owed, {counts['no pdf']} no pdf")
    if prompt_change == "keep" and counts["prompt changed"]:
        message += ". Prompt changed rows are kept as they are (--keep-old)"
    message += f". Estimated cost about ${estimate:.2f}"
    return message


def prompt_change_error(counts: dict, prompt_change: str) -> str | None:
    """The run stops when some rows were made with another prompt and nobody said what to do with them."""

    changed = counts["prompt changed"]
    if changed == 0 or prompt_change != "stop":
        return None
    return (f"prompt: {changed} rows were made with a different version of the prompt. "
            "Rerun with --redo-changed to pay for them again, or --keep-old to use the old answers")
