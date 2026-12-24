"""The gatekeeper's pure rules: who may be emailed, from plain dicts only.

One email per address and world per list. The reason is the first rule that applies, in the order
written in the task. The module never reads the clock, the database or the disk, and it logs
nothing. No address or case name ever leaves it in a message.
"""

import math
from datetime import UTC, date, datetime, timedelta

from enrichment.config import (
    BLOCK_CATEGORIES,
    BLOCK_NOT_INTERESTED,
    GENERIC_EMAIL_PREFIXES,
    HELD_EXPERT_NAMES,
    HELD_EXPERTS,
    MIN_DAYS_BETWEEN_EMAILS,
    NOT_INTERESTED_CATEGORY,
    SUB_EXPERTS,
    WARM_CATEGORIES,
)
from enrichment.email_lookup import EMAIL_PATTERN

WORLD_MAIN = "MAIN"
WORLD_SUB = "SUB"

# A candidate whose expert counts every case ranks after every word in a fit rule.
ALL_NAMED_RANK = 1000
MINIMUM_CASE_NAME_CHARS = 8
REPORT_FIELDS = (
    "run",
    "row",
    "expert",
    "retainer",
    "email",
    "case_name",
    "fit",
    "confidence",
    "world",
    "reason",
    "warm_cold_new",
    "last_email",
    "notes",
)
FILING_DATE_FORMATS = (
    "%m/%d/%Y",
    "%m/%d/%y",
    "%Y/%m/%d",
    "%B %d, %Y",
    "%b %d, %Y",
)


def normalize_email(value) -> str:
    """An address compared trimmed and in lower case."""

    return str(value or "").strip().lower()


def normalize_word(value) -> str:
    """A category or case name with its spaces and case normalised."""

    return " ".join(str(value or "").casefold().split())


def world_of_expert(expert: str) -> str:
    return WORLD_SUB if expert in SUB_EXPERTS else WORLD_MAIN


def as_datetime(value) -> datetime | None:
    """A time as an aware datetime in UTC when it carries no zone."""

    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def parse_filing_date(value) -> date | None:
    """The sheet's Date Filed as a date, or None when it is missing or unreadable."""

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for pattern in FILING_DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()  # noqa: DTZ007
        except ValueError:
            continue
    return None


def rule_for_expert(rules: dict, expert: str) -> dict:
    return rules.get(expert) or rules["default"]


def retainer_status(expert: str, retainers: dict) -> str:
    """Whether the expert is a retainer: yes, no, or unknown when it has no link."""

    if expert not in retainers:
        return "unknown"
    return "yes" if retainers[expert] else "no"


def fit_label(candidate: dict, rule: dict) -> str:
    if rule.get("all_named") is True:
        return "all named"
    return str(candidate.get("fit_value") or "").strip()


def fit_rank(candidate: dict, rule: dict) -> int | None:
    """The place of this case's fit word, or None when the case is not a fit."""

    if rule.get("all_named") is True:
        return ALL_NAMED_RANK
    words = [normalize_word(word) for word in rule.get("values") or []]
    value = normalize_word(candidate.get("fit_value"))
    if not value or value not in words:
        return None
    return words.index(value)


def _rows(history: dict, key: str) -> list[dict]:
    return [row for row in history.get(key) or [] if isinstance(row, dict)]


def _in_worlds(row: dict, worlds: tuple) -> bool:
    return row.get("world") in worlds


def _categories(rows: list[dict], key: str) -> set[str]:
    return {normalize_word(row.get(key)) for row in rows if row.get(key)}


def block_sign(history: dict, world: str, block_not_interested: bool) -> str | None:
    """The first block sign of this address in the candidate's world, or None."""

    leads = _rows(history, "leads")
    emails = _rows(history, "emails")
    own = (world,)
    # A SUB candidate must also honour unsubscribes and BLOCKED leads of the main account.
    with_main = (world, WORLD_MAIN) if world == WORLD_SUB else (world,)

    own_emails = [row for row in emails if _in_worlds(row, own)]
    all_emails = [row for row in emails if _in_worlds(row, with_main)]
    all_leads = [row for row in leads if _in_worlds(row, with_main)]
    own_leads = [row for row in leads if _in_worlds(row, own)]

    for row in own_emails:
        if row.get("is_bounced") and not row.get("sender_bounce"):
            return "bounced"

    for row in all_emails:
        if row.get("is_unsubscribed"):
            return "unsubscribed"
    for row in all_leads:
        if row.get("is_unsubscribed"):
            return "unsubscribed"

    for row in all_leads:
        if normalize_word(row.get("status")) == "blocked":
            return "blocked"

    categories = _categories(own_leads, "category") | _categories(own_emails, "lead_category")
    for name in BLOCK_CATEGORIES:
        if normalize_word(name) in categories:
            return name
    if block_not_interested and normalize_word(NOT_INTERESTED_CATEGORY) in categories:
        return NOT_INTERESTED_CATEGORY
    return None


def reached(email: dict) -> bool:
    """True when the email was actually sent and did not bounce on our own side."""

    if email.get("sender_bounce"):
        return False
    return as_datetime(email.get("sent_time")) is not None


def last_reached(history: dict, world: str) -> datetime | None:
    """The most recent email to this address in this world that reached it."""

    times = [as_datetime(row.get("sent_time")) for row in _rows(history, "emails")
             if row.get("world") == world and reached(row)]
    times = [moment for moment in times if moment is not None]
    return max(times) if times else None


def last_for_expert(history: dict, expert: str,
                    campaign_experts: dict) -> tuple[datetime | None, bool]:
    """The last email sent for this expert, and whether any campaign is mapped to it."""

    mapped = {str(key) for key, value in campaign_experts.items() if value == expert}
    if not mapped:
        return None, False
    times = []
    for row in _rows(history, "emails"):
        if not reached(row):
            continue
        if str(row.get("campaign_id")) not in mapped:
            continue
        moment = as_datetime(row.get("sent_time"))
        if moment is not None:
            times.append(moment)
    return (max(times) if times else None), True


def _strings(value):
    """Every string inside a custom fields value, at any depth."""

    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def holds_case_name(history: dict, case_name: str) -> bool:
    """True when a lead's custom fields or an email's subject or body holds the case name."""

    name = normalize_word(case_name)
    if len(name) < MINIMUM_CASE_NAME_CHARS:
        return False
    for lead in _rows(history, "leads"):
        for text in _strings(lead.get("custom_fields")):
            if name in normalize_word(text):
                return True
    for email in _rows(history, "emails"):
        if name in normalize_word(email.get("subject")):
            return True
        if name in normalize_word(email.get("body")):
            return True
    return False


def temperature(history: dict, world: str) -> str:
    """warm when a reply category says so, else cold when emailed before, else new."""

    leads = [row for row in _rows(history, "leads") if row.get("world") == world]
    emails = [row for row in _rows(history, "emails") if row.get("world") == world]
    categories = _categories(leads, "category") | _categories(emails, "lead_category")
    warm = {normalize_word(name) for name in WARM_CATEGORIES}
    if categories & warm:
        return "warm"
    if any(reached(row) for row in emails):
        return "cold"
    return "new"


def _number(value, default):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(number):
        return default
    return number


def _best_key(result: dict, position: int) -> tuple:
    """The total order of rule 7. The last two parts only break a tie no data should leave."""

    filed = parse_filing_date(result.get("_filed"))
    confidence = _number(result.get("confidence"), float("-inf"))
    run = _number(result.get("run"), float("inf"))
    row = _number(result.get("row"), float("inf"))
    return (
        0 if result.get("retainer") == "yes" else 1,
        result["_fit_rank"],
        1 if result["_no_prompt"] else 0,
        -confidence,
        -(filed.toordinal() if filed else date.min.toordinal()),
        run,
        row,
        str(result.get("expert") or ""),
        position,
    )


def _notes_text(notes: list[str]) -> str:
    return "; ".join(notes)


def _decide_one(candidate: dict, history: dict, check_time: datetime, rules: dict,
                campaign_experts: dict, min_days: int,
                block_not_interested: bool, held_experts: tuple) -> dict:
    expert = str(candidate.get("expert") or "")
    world = world_of_expert(expert)
    email = normalize_email(candidate.get("email"))
    notes = []
    if not email:
        notes.append("no email")
    elif not EMAIL_PATTERN.match(email):
        notes.append("bad email")
    elif email.partition("@")[0] in GENERIC_EMAIL_PREFIXES:
        notes.append("generic inbox")
    if candidate.get("no_prompt") is True:
        notes.append("no prompt, fit from the match")

    rule = rule_for_expert(rules, expert)
    rank = fit_rank(candidate, rule)
    world_last = last_reached(history, world)
    result = {
        "run": candidate.get("run"),
        "row": candidate.get("row"),
        "expert": expert,
        "retainer": candidate.get("retainer") or "unknown",
        "email": email,
        "case_name": str(candidate.get("case_name") or ""),
        "fit": fit_label(candidate, rule),
        "confidence": candidate.get("confidence"),
        "world": world,
        "reason": None,
        "warm_cold_new": temperature(history, world),
        "last_email": world_last.date().isoformat() if world_last else "",
        "notes": "",
        "_fit_rank": rank,
        "_no_prompt": candidate.get("no_prompt") is True,
        "_filed": candidate.get("filed"),
        "_groupable": bool(email) and bool(EMAIL_PATTERN.match(email)),
    }

    if not email:
        result["reason"] = "no email"
        result["notes"] = _notes_text(notes)
        return result
    if not EMAIL_PATTERN.match(email):
        result["reason"] = "bad email"
        result["notes"] = _notes_text(notes)
        return result

    if rank is None:
        result["reason"] = "no fit"
        result["notes"] = _notes_text(notes)
        return result

    if expert in held_experts:
        result["reason"] = "expert on hold"
        result["notes"] = _notes_text(notes)
        return result

    sign = block_sign(history, world, block_not_interested)
    if sign:
        result["reason"] = sign
        result["notes"] = _notes_text(notes)
        return result

    if world_last is not None:
        age = check_time - world_last
        if age < timedelta(days=min_days):
            days = max(age.days, 0)
            result["reason"] = f"emailed {days} days ago"
            result["last_email"] = world_last.date().isoformat()
            result["notes"] = _notes_text(notes)
            return result

    if holds_case_name(history, candidate.get("case_name")):
        result["reason"] = "already emailed about this case"
        result["notes"] = _notes_text(notes)
        return result

    expert_last, known = last_for_expert(history, expert, campaign_experts)
    if not known:
        notes.append("campaign unknown")
    else:
        filed = parse_filing_date(candidate.get("filed"))
        if filed is None:
            notes.append("no filing date")
        elif expert_last is not None and filed <= expert_last.date():
            result["reason"] = "older case"
            result["last_email"] = expert_last.date().isoformat()

    result["notes"] = _notes_text(notes)
    return result


def evaluate(candidates: list[dict], histories: dict[str, dict], check_time: datetime,
             rules: dict, campaign_experts: dict,
             min_days: int = MIN_DAYS_BETWEEN_EMAILS,
             block_not_interested: bool = BLOCK_NOT_INTERESTED,
             held_experts: tuple = HELD_EXPERTS + HELD_EXPERT_NAMES) -> list[dict]:
    """The report row of every candidate, in the order the candidates came.

    A candidate that passes every earlier rule may still lose rule 7: one email per address and
    world per list, and only the best case wins.
    """

    moment = as_datetime(check_time)
    results = []
    for candidate in candidates:
        key = normalize_email(candidate.get("email"))
        history = histories.get(key) or {}
        results.append(_decide_one(candidate, history, moment, rules, campaign_experts,
                                   min_days, block_not_interested, held_experts))

    groups = {}
    for position, result in enumerate(results):
        if result["reason"] is None and result["_groupable"]:
            groups.setdefault((result["email"], result["world"]), []).append(position)

    for positions in groups.values():
        winner = min(positions, key=lambda position: _best_key(results[position], position))
        for position in positions:
            results[position]["reason"] = (
                "may be emailed" if position == winner else "better case in this list")

    for result in results:
        if result["reason"] is None:
            result["reason"] = "may be emailed"

    return [{field: result[field] for field in REPORT_FIELDS} for result in results]
