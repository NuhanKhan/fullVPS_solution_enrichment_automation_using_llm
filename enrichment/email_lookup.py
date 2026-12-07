import re
import time

from openai import OpenAI

from enrichment.budget import MonthBudget
from enrichment.config import (
    EMAIL_LOOKUP_MODEL,
    ESTIMATED_LOOKUP_COST,
    FIRM_NAME_STOPWORDS,
    GENERIC_EMAIL_PREFIXES,
    LOOKUP_PROVIDER,
    LOOKUP_PROVIDER_NAMES,
)
from enrichment.llm import chat, parse_json_response
from enrichment.lookup_rules import DEFAULT_RULE, case_wants_lookup
from enrichment.prompt_template import fill_template
from enrichment.steps import NO_STEPS, NoSteps, elapsed_ms, now_utc

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
WORD = re.compile(r"[a-z0-9]+")


def needs_lookup(attorney: dict, extract: dict, rule: dict | None) -> bool:
    """Look up named attorneys with no email, on cases the expert's rule wants a lookup for."""

    if attorney.get("email"):
        return False
    if not attorney.get("first_name") and not attorney.get("last_name"):
        return False
    return case_wants_lookup(rule or DEFAULT_RULE, extract)


def name_key(attorney: dict) -> tuple[str, str] | None:
    """The key an attorney is known by across experts, or None when the name is too thin.

    A last name of fewer than two letters is not used, so a stray initial never stands for a person.
    """

    first = str(attorney.get("first_name") or "").strip().lower()
    last = str(attorney.get("last_name") or "").strip().lower()
    if len(last) < 2:
        return None
    return (first, last)


def saved_email_fields(attorney: dict) -> dict:
    """The four fields a finished lookup leaves on an attorney."""

    return {
        "email": attorney.get("email") or "",
        "search_query": attorney.get("search_query") or "",
        "email_source": attorney.get("email_source") or "",
        "email_check": attorney.get("email_check") or "",
    }


def known_from_saved(rows: list[dict]) -> dict:
    """The lookup answers already saved for one complaint, by name, across all experts.

    Only an attorney with a search_query was asked. An answer with an email wins over one
    without, whatever order the rows come in.
    """

    known = {}
    for extract in rows:
        for attorney in extract.get("attorneys") or []:
            if not attorney.get("search_query"):
                continue
            key = name_key(attorney)
            if key is None:
                continue
            saved = saved_email_fields(attorney)
            if key not in known or (saved["email"] and not known[key]["email"]):
                known[key] = saved
    return known


def carry_earlier_lookups(extract: dict, earlier: dict | None) -> dict:
    """Give a new answer the lookups the earlier answer of the same complaint already paid for.

    An attorney with no email in the new answer takes the earlier lookup of the same name (found or
    not found), so fill_missing_emails sees it as asked and never pays for it again. An email the
    complaint itself gives always wins. Returns a new extract; neither input is changed.
    """

    known = known_from_saved([earlier or {}])
    if not known:
        return extract

    attorneys = []
    for attorney in extract.get("attorneys") or []:
        key = name_key(attorney)
        if attorney.get("email") or attorney.get("search_query") or key is None or key not in known:
            attorneys.append(attorney)
            continue
        saved = known[key]
        result = {**attorney, "needs_email_search": True, "search_query": saved["search_query"],
                  "email_source": saved["email_source"], "email_check": saved["email_check"]}
        if saved["email"]:
            result = merge_email(result, saved["email"])
        attorneys.append(result)
    return {**extract, "attorneys": attorneys}


def build_lookup_messages(system: str, user_template: str, attorney: dict, firm: str | None) -> tuple[list[dict] | None, str | None]:
    values = {
        "first_name": attorney.get("first_name") or "",
        "last_name": attorney.get("last_name") or "",
        "firm": firm or "unknown",
        "address": attorney.get("address") or "unknown",
        "phone": attorney.get("phone") or "unknown",
    }
    user, error = fill_template(user_template, values)
    if error:
        return (None, error)

    return ([{"role": "system", "content": system}, {"role": "user", "content": user}], None)


def parse_lookup_email(content: str) -> tuple[str | None, str | None]:
    """Read {"emails": [...]} from the reply. Returns ("", None) when nothing valid was found."""

    data, error = parse_json_response(content)
    if error:
        return (None, error)

    emails = data.get("emails")
    if not isinstance(emails, list):
        return (None, "reply has no emails list")

    for email in emails:
        if not isinstance(email, str):
            continue
        cleaned = email.strip().lower().removeprefix("mailto:")
        if EMAIL_PATTERN.match(cleaned):
            return (cleaned, None)

    return ("", None)


def merge_email(attorney: dict, email: str) -> dict:
    """Copy every field and overwrite only the email, so nothing else is dropped."""

    return {**attorney, "email": email}


def email_check(email: str, firm: str | None) -> str:
    """Flag a looked up email for review. Nothing is rejected, Perplexity answers are guesses.

    A domain that shares no word with the firm name can still be right (some firms use short or
    unrelated domains), so "domain does not match firm" means check by hand, not wrong.
    """

    local, _, domain = email.lower().partition("@")
    if local in GENERIC_EMAIL_PREFIXES:
        return "generic inbox"

    firm_words = []
    for word in WORD.findall((firm or "").lower()):
        if len(word) >= 3 and word not in FIRM_NAME_STOPWORDS:
            firm_words.append(word)
    if not firm_words:
        return "no firm to compare"

    for word in firm_words:
        if word in domain:
            return "domain matches firm"
    return "domain does not match firm"


def lookup_email(client: OpenAI, messages: list[dict]) -> tuple[str | None, float, dict, str | None]:
    """One Perplexity call. Returns (email or "", cost, meta, None) or (None, cost, meta, error)."""

    content, cost, meta, error = chat(client, EMAIL_LOOKUP_MODEL, messages, json_mode=False,
                                      provider=LOOKUP_PROVIDER, provider_names=LOOKUP_PROVIDER_NAMES)
    if error:
        return (None, cost, meta, f"llm: {error}")

    email, error = parse_lookup_email(content)
    if error:
        return (None, cost, meta, f"parse: {error}")

    return (email, cost, meta, None)


def fill_missing_emails(client: OpenAI, system: str, user_template: str, extract: dict,
                        lookup_enabled: bool, rule: dict | None = None, known: dict | None = None,
                        steps=NO_STEPS, remembered_only: bool = False,
                        month: MonthBudget | None = None) -> tuple[dict, float, list[str]]:
    """Look up missing emails. Adds needs_email_search, search_query, email_source and email_check to every attorney.

    With lookup_enabled False no call is made, but every attorney is still marked, so the columns stay the same.
    An attorney with a search_query was already asked; it is skipped and its fields are kept as they are.
    With known, an attorney whose name was already looked up for another expert takes that answer
    without a call, and every lookup that did not fail is added to known, found or not.
    With remembered_only, an attorney whose name has no usable key is marked but never asked,
    because its answer could not be remembered and a second run would pay again.

    Returns (new extract, total lookup cost, list of lookup errors for the caller to log). A failed
    lookup leaves that attorney's email empty, it never drops the row. Each paid lookup records one
    email_lookup step, whose detail never holds the attorney's name or email.
    """

    firm = extract.get("plaintiff_firm")
    attorneys = []
    errors = []
    total_cost = 0.0

    for attorney in extract["attorneys"]:
        if attorney.get("search_query"):
            result = {**attorney}
            result.setdefault("needs_email_search", not attorney.get("email"))
            result.setdefault("email_source", "document" if attorney.get("email") else "")
            result.setdefault("email_check", "")
            attorneys.append(result)
            continue

        source = ""
        if attorney.get("email"):
            source = "document"
        result = {
            **attorney,
            "needs_email_search": not attorney.get("email"),
            "search_query": "",
            "email_source": source,
            "email_check": "",
        }

        if not lookup_enabled or not needs_lookup(attorney, extract, rule):
            attorneys.append(result)
            continue

        key = name_key(attorney)
        if remembered_only and key is None:
            attorneys.append(result)
            continue
        if known is not None and key is not None and key in known:
            saved = known[key]
            result["search_query"] = saved["search_query"]
            result["email_source"] = saved["email_source"]
            result["email_check"] = saved["email_check"]
            if saved["email"]:
                result = merge_email(result, saved["email"])
            attorneys.append(result)
            continue

        messages, error = build_lookup_messages(system, user_template, attorney, firm)
        if error:
            errors.append(f"email prompt: {error}")
            attorneys.append(result)
            continue

        reservation = None
        if month is not None:
            reservation, budget_error = month.reserve(ESTIMATED_LOOKUP_COST, "email_lookup")
            if budget_error:
                errors.append(budget_error)
                if budget_error.startswith("budget:"):
                    steps.budget_stopped = True
                attorneys.append(result)
                break

        result["search_query"] = messages[1]["content"]
        started = time.monotonic()
        started_at = now_utc()
        email, cost, meta, error = lookup_email(client, messages)
        duration = elapsed_ms(started)
        total_cost += cost
        if error:
            errors.append(f"email lookup for {attorney.get('first_name')} {attorney.get('last_name')}: {error}")
            steps.record("email_lookup", "failed", started_at, duration, cost, error, meta=meta,
                         reservation=reservation)
        elif email:
            result = merge_email(result, email)
            result["email_source"] = "lookup"
            result["email_check"] = email_check(email, firm)
            steps.record("email_lookup", "ok", started_at, duration, cost,
                         f"found, {result['email_check']}", meta=meta, reservation=reservation)
        else:
            steps.record("email_lookup", "ok", started_at, duration, cost, "not found", meta=meta,
                         reservation=reservation)
        if reservation and steps.last_failed and month is not None:
            month.settle(reservation, recorded=False)
        if reservation and isinstance(steps, NoSteps) and month is not None:
            month.settle(reservation, recorded=True)

        if not error and known is not None and key is not None:
            known[key] = {
                "email": email or "",
                "search_query": result["search_query"],
                "email_source": result["email_source"],
                "email_check": result["email_check"],
            }

        attorneys.append(result)

    return ({**extract, "attorneys": attorneys}, total_cost, errors)
