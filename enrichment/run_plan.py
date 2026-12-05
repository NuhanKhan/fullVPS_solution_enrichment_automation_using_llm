import re

from enrichment.config import (
    ESTIMATED_COST_PER_ROW,
    ESTIMATED_LLM_COST_PER_ROW,
    MISTRAL_OCR_COST_PER_PAGE,
    RETRY_MAX_ATTEMPTS,
)
from enrichment.email_lookup import needs_lookup
from enrichment.fit_field import fit_is_missing
from enrichment.lookup_rules import DEFAULT_RULE

STATUSES = ("new", "cached", "prompt changed", "lookup owed", "no pdf")

HTTP_HOST = re.compile(r"^https?://([^/?#]*)", re.IGNORECASE)
PAGES_IN_DETAIL = re.compile(r"^\s*(\d[\d,]*) pages,")

AI_FAILURE_STEPS = ("llm", "parse", "validate", "prompt")


def pages_in_detail(detail: str | None) -> int | None:
    """The page count at the start of a native_text detail, e.g. "84 pages, 84 chars". None otherwise."""

    if not detail:
        return None
    match = PAGES_IN_DETAIL.match(detail)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def retry_row_estimate(error: str | None, pages: int | None, backend: str = "mistral") -> float:
    """Rough cost of trying one failed row again, read from the step that failed and its scan pages.

    A scan is priced per page plus the extraction, a native row that failed in the AI only costs the
    extraction, and anything else keeps the flat estimate. Unread steps are counted as scans of no
    known length, which is the flat estimate. A local OCR page costs nothing.
    """

    step = ""
    if error:
        step = str(error).split(":", 1)[0].strip().lower()
    if step == "ocr":
        if pages is not None:
            return pages * ocr_page_cost(backend) + ESTIMATED_LLM_COST_PER_ROW
        return ESTIMATED_COST_PER_ROW
    if step in AI_FAILURE_STEPS:
        return ESTIMATED_LLM_COST_PER_ROW
    return ESTIMATED_COST_PER_ROW


def ocr_page_cost(backend: str) -> float:
    """What one scanned page costs to read with this backend. Our own server is free."""

    if backend == "local":
        return 0.0
    return MISTRAL_OCR_COST_PER_PAGE


def largest_row_message(largest: dict | None) -> str | None:
    """One log line for the costliest row a retry would run, or None when there is no row."""

    if not largest:
        return None
    message = f"largest: row {largest['row_index']}, about ${largest['cost']:.2f}"
    if largest.get("pages") is not None:
        message += f" ({largest['pages']} page scan)"
    return message


def left_out_message(left_out: int) -> str | None:
    """One log line for the failed rows a retry skips because they already used up their attempts."""

    if not left_out:
        return None
    if left_out == 1:
        return f"retry: 1 row was left out, already tried {RETRY_MAX_ATTEMPTS} times"
    return f"retry: {left_out} rows were left out, already tried {RETRY_MAX_ATTEMPTS} times"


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
               url: str = "", non_pdf_hosts: tuple = (), fit_field: str | None = None) -> str:
    """What a run would do with one row: one of STATUSES.

    An entry without a prompt_version cannot be trusted to match the prompt, so it counts as changed.
    A saved answer without the fit label its prompt asks for does not count as saved, so the row is
    "new" and is extracted again, even when --keep-old would otherwise use the old answer.
    A new row on a host that holds no PDF is "no pdf": it still runs, fails at strip: for free, and costs nothing.
    """

    if cached is None:
        if is_non_pdf_link(url, non_pdf_hosts):
            return "no pdf"
        return "new"
    if fit_is_missing(cached.get("extract") or {}, fit_field):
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


def paid_rows(counts: dict, prompt_change: str) -> int:
    """How many selected rows may make a paid call: new, an owed lookup, or a redo of a changed prompt."""

    rows = counts["new"] + counts["lookup owed"]
    if prompt_change != "keep":
        rows += counts["prompt changed"]
    return rows


def estimate_cost(counts: dict, prompt_change: str, cost_per_row: float) -> float:
    """Rough cost of the rows that need the LLM. Cached rows are free, owed lookups are left out (small).

    Prompt changed rows are priced unless they are kept, so a stopped or dry run shows what a redo costs.
    No pdf rows never reach a paid call, so they cost nothing.
    """

    rows = counts["new"]
    if prompt_change != "keep":
        rows += counts["prompt changed"]
    return rows * cost_per_row


def estimate_cost_lanes(statuses: list[str], lanes: list[str], prompt_change: str,
                        cost_per_row: float, llm_cost_per_row: float) -> float:
    """Rough cost per row, priced by its lane.

    A native_only row never pays OCR, so a new one costs the LLM call alone. A read row is priced
    as a whole row, as the flat estimate always was. Cached rows and owed lookups cost nothing here.
    """

    total = 0.0
    for status, lane in zip(statuses, lanes):
        paid = status == "new"
        if status == "prompt changed" and prompt_change != "keep":
            paid = True
        if not paid:
            continue
        if lane == "native_only":
            total += llm_cost_per_row
        else:
            total += cost_per_row
    return total


def scan_not_read_message(scan_not_read: int) -> str | None:
    """One log line for the failed rows a retry leaves alone because they may not pay OCR."""

    if not scan_not_read:
        return None
    if scan_not_read == 1:
        return "retry: 1 row was left out, its scan was not read (--claims-filter)"
    return f"retry: {scan_not_read} rows were left out, their scans were not read (--claims-filter)"


def left_out_settings_message(settings: dict) -> str | None:
    """What a run left out when it was made, for the log of its resume. None when it left out nothing."""

    parts = []
    if settings.get("skip_done_tabs"):
        tabs = ", ".join(settings["skip_done_tabs"])
        parts.append(f"{settings.get('already_done', 0)} already done in {tabs}")
    if settings.get("claims_filter"):
        parts.append(f"claims filter on, {settings.get('to_read', 0)} to read, "
                     f"{settings.get('native_only', 0)} native text only, "
                     f"{settings.get('left_out_by_claims', 0)} left out by claims")
    if not parts:
        return None
    return "; ".join(parts)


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
