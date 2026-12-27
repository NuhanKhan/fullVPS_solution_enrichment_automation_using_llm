import logging
import os
import re
import time

import psycopg
from googleapiclient.discovery import Resource
from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment import runner
from enrichment.budget import MonthBudget, check_month
from enrichment.claims_filter import (
    LEAVE_OUT,
    NATIVE_ONLY,
    READ,
    claims_lane,
    load_claims_filter,
)
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    EMAIL_LOOKUP_RULES_PATH,
    ESTIMATED_COST_PER_ROW,
    ESTIMATED_LLM_COST_PER_ROW,
    MATCH_RUN_EXPERT,
    NON_PDF_HOSTS,
    OCR_BACKEND,
    ONELINER_FALLBACKS_PATH,
    OUTPUT_TAB_PATTERN,
    PROMPTS_DIR,
    RETRY_MAX_ATTEMPTS,
    RETRY_NO_PDF_STEPS,
    SCAN_NOT_READ_ERROR,
)
from enrichment.done_rows import read_done_links
from enrichment.email_lookup import carry_earlier_lookups, fill_missing_emails
from enrichment.export import (
    retry_tab_name,
    sheet_table_text,
    table_fingerprint,
    table_of_run,
    table_text,
)
from enrichment.extract import extract_case
from enrichment.firm_contacts import fill_from_complaint, share_firm_contacts
from enrichment.fit_field import fit_is_missing, required_fit_field
from enrichment.format_output import build_output_rows
from enrichment.job_queue import (
    add_jobs,
    create_run,
    get_run,
    queued_jobs,
    requeue_working,
    run_jobs_for_retry,
    set_retry_guard,
    set_run_output_tab,
    start_retry,
)
from enrichment.lookup_rules import load_lookup_rules, rule_for_expert
from enrichment.oneliner_fallback import (
    FALLBACK_WARNING,
    is_unusable_one_liner,
    load_fallbacks,
    resolve_one_liner,
    rules_for_expert,
)
from enrichment.pdf_text import get_pdf_text
from enrichment.prompt_template import load_prompt, prompt_version
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.run_plan import (
    count_statuses,
    estimate_cost_lanes,
    is_non_pdf_link,
    left_out_settings_message,
    lookup_still_owed,
    pages_in_detail,
    paid_rows,
    plan_message,
    prompt_change_error,
    retry_row_estimate,
    row_status,
)
from enrichment.sheet_link import parse_sheet_link, pick_input_tab
from enrichment.sheets import (
    get_service_account_email,
    get_sheet_values,
    get_tabs,
    quote_tab,
    rows_to_dicts,
)
from enrichment.steps import NO_STEPS, elapsed_ms, now_utc
from enrichment.store import (
    load_extract,
    load_ocr_text,
    peek_extract,
    save_extract,
    save_ocr_text,
)

# A dry-run error kind never carries a link.
LINK_IN_TEXT = re.compile(r"https?://\S+")


def should_process(row: dict, link_column: str) -> bool:
    link = row.get(link_column, "").strip()
    return link.startswith("http")


def select_rows(rows: list[dict], link_column: str, start_row: int, limit: int | None) -> list[dict]:
    """Rows to run, in sheet order. The limit counts only rows that will actually be processed."""

    selected = []
    for row in rows:
        if row["row_index"] < start_row:
            continue
        if not should_process(row, link_column):
            continue
        if limit is not None and len(selected) >= limit:
            break
        selected.append(row)
    return selected


def row_failed(output_rows: list[dict]) -> bool:
    """True when any row of the job carries an error.

    A match run gives several rows with different experts, so one failed expert makes the job a
    failed job even when the other experts answered. A normal run's rows share the error, so this
    is the same answer it always gave there.
    """

    for output_row in output_rows:
        if output_row.get("download_error") or output_row.get("extract_error"):
            return True
    return False


def row_error(output_rows: list[dict]) -> str | None:
    """The first real failure of the row, for jobs.error. A warning is not an error."""

    for output_row in output_rows:
        error = output_row.get("download_error") or output_row.get("extract_error")
        if error:
            return error
    return None


def job_failure(job: dict, fit_field: str | None = None) -> str | None:
    """The error that makes a finished job a failed row, or None for a good or unfinished job.

    An error from before task 017 sits in the first output row instead of jobs.error, so both are read.
    A job that only carries a warning is not failed. A row whose reply has no fit label is a failed
    row even though it was saved without an error before task 024.
    """

    if job.get("status") != "done":
        return None

    failure = job.get("error")
    output_rows = job.get("output_rows") or []
    if not failure and output_rows:
        first = output_rows[0]
        failure = first.get("download_error") or first.get("extract_error")
        if not failure and fit_is_missing(first, fit_field):
            failure = f"validate: {fit_field} is missing"
    return failure or None


def is_retryable(job: dict, hosts: tuple, fit_field: str | None = None) -> bool:
    """True when a finished job failed for a reason another attempt can pass.

    A job that only carries a warning is not retried, a job that was never finished is not touched,
    a link on a host that never holds a PDF fails again just as free, a scan the claims filter left
    unread would be left unread again, a row whose PDF never came back (download or strip failed) may
    have no PDF behind its link (user's rule), and a row that already used up RETRY_MAX_ATTEMPTS is left alone
    so one bad complaint cannot be paid for for ever.
    """

    failure = job_failure(job, fit_field)
    if failure is None:
        return False
    if failure == SCAN_NOT_READ_ERROR:
        return False
    if failure.startswith(RETRY_NO_PDF_STEPS):
        return False
    if job.get("attempts", 0) >= RETRY_MAX_ATTEMPTS:
        return False

    input_row = job.get("input_row") or {}
    link = str(input_row.get(COMPLAINT_LINK_COLUMN, "")).strip()
    return not is_non_pdf_link(link, hosts)


def error_kind(error: str) -> str:
    """The first words of an error, up to its second colon, used to count failures by kind.

    A link is replaced before the cut, so the dry-run list never prints a client URL.
    """

    text = " ".join(str(error).split())
    text = LINK_IN_TEXT.sub("<link>", text)
    parts = text.split(":", 2)
    if len(parts) < 2:
        return text
    return f"{parts[0].strip()}: {parts[1].strip()}"



def load_prompts(expert: str) -> tuple[dict | None, str | None]:
    paths = {
        "expert": os.path.join(PROMPTS_DIR, "experts", f"{expert}.txt"),
        "lookup_system": os.path.join(PROMPTS_DIR, "email_lookup_system.txt"),
        "lookup_user": os.path.join(PROMPTS_DIR, "email_lookup_user.txt"),
    }
    prompts = {}
    for name, path in paths.items():
        text, error = load_prompt(path)
        if error:
            return (None, f"prompt {path}: {error}")
        prompts[name] = text
    prompts["expert_version"] = prompt_version(prompts["expert"])

    rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
    if error:
        return (None, error)
    prompts["lookup_rule"] = rule_for_expert(rules, expert)
    prompts["fit_field"] = required_fit_field(prompts["expert"], prompts["lookup_rule"])
    if expert not in rules and "strong_fit" not in prompts["expert"]:
        logging.warning(f"no email lookups will run: the prompt of {expert} has no strong_fit "
                        f"and no rule in {EMAIL_LOOKUP_RULES_PATH}")

    fallbacks, error = load_fallbacks(ONELINER_FALLBACKS_PATH)
    if error:
        return (None, f"prompt {ONELINER_FALLBACKS_PATH}: {error}")
    prompts["oneliner_rules"] = rules_for_expert(fallbacks, expert)

    return (prompts, None)


def row_warned(output_rows: list[dict]) -> bool:
    return bool(output_rows[0].get("extract_warning"))


def correct_extract(extract: dict, row_index: int, rules: dict) -> dict:
    """Apply n8n's post-processing to a fresh extract: a usable one-liner and shared firm contacts."""

    if rules.get("document_only"):
        # Keep contacts as extracted. Never infer a common firm or invent outreach.
        eligible = (
            extract.get("expert_fit") in ("strong_fit", "possible_fit")
            and (extract.get("case_name_short") or "").strip()
            and extract["attorneys"]
        )
        if not eligible:
            return {**extract, "outreach_one_liner": None, "extract_warning": None}
        if is_unusable_one_liner(extract.get("outreach_one_liner")):
            warning = extract.get("extract_warning") or "outreach_one_liner is unusable"
            return {**extract, "outreach_one_liner": None, "extract_warning": warning}
        return extract

    one_liner, used_fallback = resolve_one_liner(extract, row_index, rules)
    warning = extract.get("extract_warning")
    if used_fallback:
        warning = FALLBACK_WARNING

    attorneys = share_firm_contacts(extract["attorneys"])
    attorneys = fill_from_complaint(attorneys)

    return {**extract, "outreach_one_liner": one_liner, "extract_warning": warning, "attorneys": attorneys}


def lookup_and_cache(pool: ConnectionPool, openrouter_client: OpenAI, prompts: dict, row_index: int,
                     entry: dict, lookup_enabled: bool, known: dict | None = None,
                     steps=NO_STEPS, month: MonthBudget | None = None) -> tuple[dict, float]:
    """Run the email lookup on entry["extract"], then save the entry. Returns (extract, lookup cost)."""

    extract, cost, lookup_errors = fill_missing_emails(
        openrouter_client, prompts["lookup_system"], prompts["lookup_user"], entry["extract"], lookup_enabled,
        prompts["lookup_rule"], known=known, steps=steps, month=month,
    )
    budget_stopped = False
    for lookup_error in lookup_errors:
        logging.error(f"row {row_index}: {lookup_error}")
        if lookup_error.startswith("budget:"):
            budget_stopped = True

    # A failed lookup is not cached, so the next run tries it again. A lookup the month refused is
    # cached with the extract, so the resume pays only the owed lookup and not the extract again.
    if not lookup_errors or budget_stopped:
        new_entry = {**entry, "cost": entry["cost"] + cost,
                     "email_lookup": lookup_enabled and not budget_stopped, "extract": extract}
        _, error = save_extract(pool, new_entry)
        if error:
            logging.warning(f"row {row_index}: not cached: {error}")

    return (extract, cost)


def get_text(pool: ConnectionPool, mistral_client: Mistral, row_index: int, url: str,
             steps=NO_STEPS, no_ocr: bool = False, month: MonthBudget | None = None) -> dict:
    """get_pdf_text, but OCR text is kept by URL, so a scanned document is never OCR'd twice.

    A saved OCR text is free and is used even by a no_ocr row. Otherwise no_ocr goes on to
    get_pdf_text, where such a row never pays for a scan.
    """

    started = time.monotonic()
    started_at = now_utc()
    stored, error = load_ocr_text(pool, url)
    if error:
        logging.warning(f"row {row_index}: unreadable OCR text, reading the PDF again: {error}")
    if stored:
        steps.record("ocr", "skipped", started_at, elapsed_ms(started), 0.0, "saved text reused")
        logging.info(f"row {row_index}: OCR text reused, no OCR paid")
        return {"text": stored["text"], "source": "ocr", "error": None, "cost": 0.0,
                "reservation": None}

    pdf_result = get_pdf_text(mistral_client, url, steps=steps, no_ocr=no_ocr, month=month)
    if pdf_result["source"] == "ocr" and not pdf_result["error"]:
        _, error = save_ocr_text(pool, url, pdf_result["text"], pdf_result["cost"])
        if error:
            logging.warning(f"row {row_index}: OCR text not kept: {error}")
    return pdf_result


def use_cached(pool: ConnectionPool, openrouter_client: OpenAI, prompts: dict, expert: str, row: dict,
               cached: dict, lookup_enabled: bool, known: dict | None = None,
               steps=NO_STEPS, month: MonthBudget | None = None) -> tuple[list[dict], float]:
    """Build the row from its stored entry. Only an owed email lookup is paid for."""

    row_index = row["row_index"]
    pdf_result = {"text": "", "source": cached["source"], "error": None, "cost": 0.0,
                  "reservation": None}
    entry = {**cached, "cost": cached.get("cost", 0.0)}

    if lookup_still_owed(cached, lookup_enabled, prompts["lookup_rule"]):
        logging.info(f"row {row_index}: cache hit, running the email lookup it skipped before")
        extract, cost = lookup_and_cache(pool, openrouter_client, prompts, row_index, entry, lookup_enabled,
                                         known=known, steps=steps, month=month)
        logging.info(f"row {row_index}: cost ${cost:.4f}")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, extract, None), cost)

    if cached.get("prompt_version") == prompts["expert_version"]:
        logging.info(f"row {row_index}: cache hit, no paid calls")
    else:
        logging.info(f"row {row_index}: cache hit from prompt {cached.get('prompt_version')}, kept (--keep-old)")
    return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, cached["extract"], None), 0.0)


def process_row(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI, prompts: dict,
                expert: str, row: dict, lookup_enabled: bool, redo_changed: bool,
                steps=NO_STEPS, text_source=None,
                known_emails: dict | None = None, no_ocr: bool = False,
                month: MonthBudget | None = None) -> tuple[list[dict], float]:
    """Run one input row end to end. Returns (output rows, dollars spent on this row).

    Never raises, a failure becomes an output row with the error. A cache hit costs 0.0, unless the
    row was cached with lookup off and lookup is now on, then only the lookup is paid for. A row made
    with another version of the prompt is extracted again only when redo_changed is set.

    text_source, when given, is a callable that returns the get_text result, so several experts can
    share one read of the same complaint. known_emails carries answers already paid for by another
    expert. steps records each finished step; NoSteps, the default, records nothing. no_ocr marks a
    job that may read the native text only, so a scan it cannot read fails for free.
    """

    row_index = row["row_index"]
    url = row[COMPLAINT_LINK_COLUMN].strip()

    started = time.monotonic()
    started_at = now_utc()
    cached, error = load_extract(pool, expert, url)
    duration = elapsed_ms(started)
    if error:
        logging.warning(f"row {row_index}: could not read the cache, processing again: {error}")
    fit_field = prompts["fit_field"]
    if cached:
        status = row_status(cached, prompts["expert_version"], lookup_enabled,
                            prompts["lookup_rule"], fit_field=fit_field)
        changed = status == "prompt changed"
        missing_fit = status == "new"
        if not missing_fit and (not changed or not redo_changed):
            steps.record("cache", "ok", started_at, duration, 0.0, "saved answer used")
            return use_cached(pool, openrouter_client, prompts, expert, row, cached, lookup_enabled,
                              known=known_emails, steps=steps, month=month)
        if missing_fit:
            steps.record("cache", "skipped", started_at, duration, 0.0, f"saved answer has no {fit_field}")
            logging.info(f"row {row_index}: saved answer has no {fit_field}, extracting again")
        else:
            steps.record("cache", "skipped", started_at, duration, 0.0, "prompt changed")
            logging.info(f"row {row_index}: prompt changed since {cached.get('prompt_version')}, extracting again")
    else:
        steps.record("cache", "skipped", started_at, duration, 0.0, "no saved answer")

    if text_source is None:
        pdf_result = get_text(pool, mistral_client, row_index, url, steps=steps, no_ocr=no_ocr,
                              month=month)
    else:
        pdf_result = text_source()
    if pdf_result.get("reservation") and month is not None:
        month.settle(pdf_result["reservation"], recorded=True)
    cost = pdf_result["cost"]
    if pdf_result["error"]:
        logging.error(f"row {row_index}: {pdf_result['error']}")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None, None), cost)
    logging.info(f"row {row_index}: {pdf_result['source']} text, {len(pdf_result['text'])} chars")

    reservation = None
    if month is not None:
        reservation, budget_error = month.reserve(ESTIMATED_LLM_COST_PER_ROW, "extract")
        if budget_error:
            steps.record("extract", "failed", now_utc(), 0, 0.0, budget_error)
            if budget_error.startswith("budget:"):
                steps.budget_stopped = True
            logging.error(f"row {row_index}: {budget_error}")
            return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None,
                                      budget_error), cost)

    started = time.monotonic()
    started_at = now_utc()
    extract, extract_cost, extract_meta, error = extract_case(openrouter_client, prompts["expert"],
                                                              pdf_result["text"], row_index, fit_field)
    duration = elapsed_ms(started)
    cost += extract_cost
    if error:
        steps.record("extract", "failed", started_at, duration, extract_cost, error, meta=extract_meta,
                     reservation=reservation)
        if reservation and steps.last_failed and month is not None:
            month.settle(reservation, recorded=False)
        logging.error(f"row {row_index}: extract: {error} (${cost:.4f} spent)")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None, error), cost)
    steps.record("extract", "ok", started_at, duration, extract_cost,
                 f"{extract.get('expert_fit')}, {len(extract['attorneys'])} attorneys", meta=extract_meta,
                 reservation=reservation)
    if reservation and steps.last_failed and month is not None:
        month.settle(reservation, recorded=False)
    extract = correct_extract(extract, row_index, prompts["oneliner_rules"])
    if cached:
        extract = carry_earlier_lookups(extract, cached.get("extract"))
    logging.info(f"row {row_index}: {extract.get('expert_fit')}, {len(extract['attorneys'])} attorneys")
    if extract["extract_warning"]:
        logging.warning(f"row {row_index}: {extract['extract_warning']}, data kept")

    entry = {"url": url, "expert": expert, "prompt_version": prompts["expert_version"],
             "source": pdf_result["source"], "cost": cost, "extract": extract}
    extract, lookup_cost = lookup_and_cache(pool, openrouter_client, prompts, row_index, entry, lookup_enabled,
                                            known=known_emails, steps=steps, month=month)
    cost += lookup_cost

    logging.info(f"row {row_index}: cost ${cost:.4f}")
    return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, extract, None), cost)


def plan_rows(pool: ConnectionPool, selected: list[dict], expert: str, current_version: str,
              lookup_enabled: bool, rule: dict | None = None,
              non_pdf_hosts: tuple = (), fit_field: str | None = None) -> list[str]:
    """What the run would do with each selected row, read from the store only. Free."""

    statuses = []
    for row in selected:
        url = row[COMPLAINT_LINK_COLUMN].strip()
        cached, _ = peek_extract(pool, expert, url)
        statuses.append(row_status(cached, current_version, lookup_enabled, rule, url, non_pdf_hosts,
                                   fit_field))
    return statuses


def open_sheet(service: Resource, link: str, input_tab: str | None) -> tuple[dict | None, str | None]:
    """Turn the --link (and optional --input-tab) into {"sheet_id", "input_tab", "titles"}."""

    parsed, error = parse_sheet_link(link)
    if error:
        return (None, error)

    tabs, error = get_tabs(service, parsed["sheet_id"])
    if error:
        if "HttpError 403" not in error:
            return (None, f"cannot open the sheet ({error})")
        email, _ = get_service_account_email()
        return (None, f"cannot open the sheet ({error}). Is it shared with {email}?")

    tab, error = pick_input_tab(tabs, parsed["gid"], input_tab)
    if error:
        return (None, error)

    titles = []
    for entry in tabs:
        titles.append(entry["title"])
    return ({"sheet_id": parsed["sheet_id"], "input_tab": tab, "titles": titles}, None)


def prepare_sheet(service: Resource, link: str, input_tab: str | None, output_tab: str | None,
                  start_row: int, limit: int | None, done_tabs: list[str] | None = None,
                  fit_field: str | None = None,
                  claims_filter: dict | None = None) -> tuple[dict | None, str | None]:
    """Open the sheet, read the input tab and select the rows to run.

    Shared by the expert run and the match run, so both pick the tab and its rows the same way.
    A new expert run may also leave out the complaints a done tab already answered (done_tabs and
    fit_field) and classify the rest by the sheet's Claims column (claims_filter). The counts
    describe the whole tab after the done tabs are left out, before start_row and limit.
    Returns {"sheet_id", "input_tab", "selected", ...counts} or (None, error).
    """

    sheet, error = open_sheet(service, link, input_tab)
    if error:
        return (None, error)
    sheet_id = sheet["sheet_id"]
    input_tab = sheet["input_tab"]
    if output_tab is not None and input_tab == output_tab:
        return (None, f"input and output tab are both {input_tab!r}, the results would be appended to the input")
    if done_tabs and output_tab in done_tabs:
        return (None, f"done: {output_tab!r} is also the output tab, the run would overwrite its results")
    output_tab_label = "default, one tab per run"
    if output_tab is not None:
        output_tab_label = repr(output_tab)
    logging.info(f"sheet {sheet_id}, input tab {input_tab!r}, output tab {output_tab_label}")

    values, error = get_sheet_values(service, sheet_id, quote_tab(input_tab))
    if error:
        return (None, f"read {input_tab}: {error}")

    rows, error = rows_to_dicts(values)
    if error:
        return (None, f"input tab {input_tab}: {error}")
    if COMPLAINT_LINK_COLUMN not in values[0]:
        return (None, f"input tab {input_tab} has no '{COMPLAINT_LINK_COLUMN}' column")

    links_total = 0
    for row in rows:
        if should_process(row, COMPLAINT_LINK_COLUMN):
            links_total += 1

    already_done = 0
    done_tabs_used = []
    if done_tabs:
        done, done_tabs_used, error = read_done_links(service, sheet_id, input_tab, done_tabs,
                                                      sheet["titles"], fit_field)
        if error:
            return (None, error)
        kept = []
        for row in rows:
            if should_process(row, COMPLAINT_LINK_COLUMN) and row[COMPLAINT_LINK_COLUMN].strip() in done:
                already_done += 1
                continue
            kept.append(row)
        rows = kept

    lanes = {}
    to_read = 0
    native_only = 0
    left_out_by_claims = 0
    if claims_filter is not None:
        if "Claims" not in values[0]:
            return (None, f"claims: input tab {input_tab} has no 'Claims' column")
        kept = []
        for row in rows:
            if not should_process(row, COMPLAINT_LINK_COLUMN):
                kept.append(row)
                continue
            lane = claims_lane(row, claims_filter)
            lanes[row["row_index"]] = lane
            if lane == LEAVE_OUT:
                left_out_by_claims += 1
                continue
            if lane == READ:
                to_read += 1
            else:
                native_only += 1
            kept.append(row)
        rows = kept

    selected = select_rows(rows, COMPLAINT_LINK_COLUMN, start_row, limit)
    no_ocr_rows = set()
    for row in selected:
        if lanes.get(row["row_index"]) == NATIVE_ONLY:
            no_ocr_rows.add(row["row_index"])

    return ({"sheet_id": sheet_id, "input_tab": input_tab, "selected": selected,
             "links_total": links_total, "already_done": already_done,
             "done_tabs_used": done_tabs_used, "to_read": to_read, "native_only": native_only,
             "left_out_by_claims": left_out_by_claims, "lanes": lanes,
             "no_ocr_rows": no_ocr_rows}, None)


def remaining_paid_work(pool: ConnectionPool, run_id: int, expert: str, prompts: dict,
                        lookup_enabled: bool, prompt_change: str) -> tuple[bool | None, str | None]:
    """True when a queued or working job of the run may still make a paid call.

    Reads the store only. A cache that cannot be read counts as paid work, because the row may pay.
    """

    jobs, error = queued_jobs(pool, run_id)
    if error:
        return None, error
    for input_row in jobs:
        url = str(input_row.get(COMPLAINT_LINK_COLUMN, "")).strip()
        cached, error = peek_extract(pool, expert, url)
        if error:
            return True, None
        status = row_status(cached, prompts["expert_version"], lookup_enabled,
                            prompts["lookup_rule"], url, NON_PDF_HOSTS, prompts["fit_field"])
        if status in ("new", "lookup owed"):
            return True, None
        if status == "prompt changed" and prompt_change != "keep":
            return True, None
    return False, None


def cleared_run_error(pool: ConnectionPool, run_id: int, step: str = "resume") -> str | None:
    """Refuse a run whose answers retention deleted. Called again under the run lock.

    A resume reads the run once before it takes the lock. A purge can clear the run in that
    window, so the check is repeated after the lock is held: from then on the purge cannot take
    the run lock and cannot clear anything.
    """

    run, error = get_run(pool, run_id)
    if error:
        return error
    if run is not None and run["cleared_at"] is not None:
        return f"{step}: run {run_id} was cleared after 90 days, its answers are gone"
    return None


def resume_details(pool: ConnectionPool, run_id: int, expert: str | None,
                   allow_finished: bool = False) -> tuple[dict | None, str | None]:
    """The run and the settings a resume uses, after the checks every resume shares.

    expert is only checked when given: it must match the run, so --expert cannot silently change the
    prompt a resume uses. lookup_enabled and prompt_change always come from the run's settings.
    A finished run is only resumed when allow_finished is set, which a board run needs because its
    export may have failed after the workers finished.
    """

    run, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if run is None:
        return (None, f"resume: run {run_id} not found")
    if run["cleared_at"] is not None:
        return (None, f"resume: run {run_id} was cleared after 90 days, its answers are gone")
    if run["status"] == "finished" and not allow_finished:
        return (None, f"resume: run {run_id} is finished, nothing to do")
    if expert is not None and expert != run["expert"]:
        return (None, f"resume: run {run_id} was made with expert {run['expert']}, not {expert}")

    settings = run["settings"] or {}
    return ({"run": run, "lookup_enabled": settings.get("lookup_enabled", True),
             "prompt_change": settings.get("prompt_change", "stop")}, None)


def retry_plan(pool: ConnectionPool, run_id: int,
               hosts: tuple = NON_PDF_HOSTS) -> tuple[dict | None, str | None]:
    """The failed rows a --retry-failed command would try again, and what it may cost.

    Only a finished run can be retried. An unfinished run is continued with --resume, which is the
    only other way to pick its queued or working jobs up.
    """

    run, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if run is None:
        return (None, f"retry: run {run_id} not found")
    if run["cleared_at"] is not None:
        return (None, f"retry: run {run_id} was cleared after 90 days, its answers are gone")
    if run["status"] != "finished":
        return (None, f"retry: run {run_id} is {run['status']}, continue it with --resume {run_id}")

    if run["expert"] == MATCH_RUN_EXPERT:
        # A match run has no expert file to load. A missing fit label already failed that
        # expert's row when it was made, so there is no extra label to check here.
        fit_field = None
    else:
        prompts, error = load_prompts(run["expert"])
        if error:
            return (None, error)
        fit_field = prompts["fit_field"]

    jobs, error = run_jobs_for_retry(pool, run_id)
    if error:
        return (None, error)

    retryable = []
    left_out = 0
    scan_not_read = 0
    kinds = {}
    estimate = 0.0
    largest = None
    for job in jobs:
        failure = job_failure(job, fit_field)
        if failure is None:
            continue
        if is_retryable(job, hosts, fit_field):
            kind = error_kind(failure)
            kinds[kind] = kinds.get(kind, 0) + 1
            retryable.append(job)
            pages = None
            if failure.startswith("ocr:"):
                pages = pages_in_detail(job.get("native_text"))
            row_estimate = retry_row_estimate(failure, pages, OCR_BACKEND)
            estimate += row_estimate
            if largest is None or row_estimate > largest["cost"]:
                largest = {"row_index": job["row_index"], "cost": row_estimate, "pages": pages}
            continue
        if failure == SCAN_NOT_READ_ERROR:
            scan_not_read += 1
            continue
        input_row = job.get("input_row") or {}
        link = str(input_row.get(COMPLAINT_LINK_COLUMN, "")).strip()
        if not is_non_pdf_link(link, hosts):
            left_out += 1

    return ({"run": run, "jobs": retryable, "kinds": kinds, "estimated_cost_usd": round(estimate, 4),
             "largest": largest, "left_out": left_out, "scan_not_read": scan_not_read}, None)


def protect_retry_tab(pool: ConnectionPool, service: Resource, run: dict) -> tuple[bool | None, str | None]:
    """Decide where the retry may write before a single job is put back.

    A tab that still holds the table the run exported may be written again. An edited, sorted or
    missing tab is left alone and the retry goes to the first free retry tab. The guard records
    what the tab held, so the write after the retry checks the same thing once more.
    """

    run_id = run["id"]
    sheet_id = run["sheet_id"]
    tab = run["output_tab"] or OUTPUT_TAB_PATTERN.format(run_id=run_id)

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return (None, f"export: {error}")
    titles = []
    for entry in tabs:
        titles.append(entry["title"])

    header, rows, error = table_of_run(pool, run_id)
    if error:
        return (None, error)

    reason = None
    if tab not in titles:
        reason = f"tab {tab!r} is gone"
    else:
        values, error = get_sheet_values(service, sheet_id, quote_tab(tab))
        if error:
            reason = f"tab {tab!r} cannot be read: {error}"
        else:
            if sheet_table_text(values) != table_text(header, rows):
                reason = f"tab {tab!r} was edited or sorted since the upload"

    if reason:
        new_tab = retry_tab_name(titles, run_id)
        _, error = set_run_output_tab(pool, run_id, new_tab)
        if error:
            return (None, error)
        logging.warning(f"retry: run {run_id}: {reason}, the retry goes to a new tab {new_tab!r}")
        return (True, None)

    guard = {"tab": tab, "rows": len(rows), "fingerprint": table_fingerprint(header, rows)}
    _, error = set_retry_guard(pool, run_id, guard)
    if error:
        return (None, error)
    return (True, None)


def prepare_retry(pool: ConnectionPool, service: Resource, run_id: int) -> tuple[dict | None, str | None]:
    """Take the run lock, plan under it, protect the tab, and put the failed jobs back.

    The returned lock_connection belongs to the caller, who must release it after the workers and
    export finish. On every error path this function releases it itself, and it also returns None
    when the fresh plan under the lock has nothing left to retry.
    """

    lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
    if error:
        return (None, error)
    try:
        plan, error = retry_plan(pool, run_id)
        if error:
            return (None, error)
        if not plan["jobs"]:
            return ({"run": plan["run"], "jobs": [], "kinds": plan["kinds"],
                     "estimated_cost_usd": plan["estimated_cost_usd"], "queued": 0,
                     "left_out": plan["left_out"], "scan_not_read": plan["scan_not_read"],
                     "lock_connection": None}, None)

        _, error = protect_retry_tab(pool, service, plan["run"])
        if error:
            return (None, error)

        job_ids = []
        for job in plan["jobs"]:
            job_ids.append(job["id"])
        queued, error = start_retry(pool, run_id, job_ids)
        if error:
            return (None, error)
        prepared = {"run": plan["run"], "jobs": plan["jobs"], "kinds": plan["kinds"],
                    "estimated_cost_usd": plan["estimated_cost_usd"], "queued": queued,
                    "lock_connection": lock_connection}
        lock_connection = None
        return (prepared, None)
    finally:
        if lock_connection is not None:
            release_run_lock(lock_connection)


def resume_run(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI, run_id: int,
               expert: str | None, workers: int, max_cost: float | None,
               lock_connection: psycopg.Connection | None = None) -> tuple[dict | None, str | None]:
    """Continue a running or stopped run with the expert and settings stored on it. No sheet read.

    Every working job goes back in the queue right away, because this process holds the run lock:
    such a job belongs to a process that died. Then the workers continue the rest.

    lock_connection is passed in when a retry already holds the lock; then this function neither
    takes nor releases it, and the caller keeps it until the workers are done.
    """

    details, error = resume_details(pool, run_id, expert)
    if error:
        return (None, error)

    run = details["run"]
    expert = run["expert"]
    lookup_enabled = details["lookup_enabled"]
    prompt_change = details["prompt_change"]

    prompts, error = load_prompts(expert)
    if error:
        return (None, error)

    paid, error = remaining_paid_work(pool, run_id, expert, prompts, lookup_enabled, prompt_change)
    if error:
        return (None, error)
    _, month_error = check_month(pool)
    if month_error:
        if paid:
            return (None, month_error)
        logging.warning(f"{month_error}; every remaining row is cached, so this resume makes "
                        "no paid calls")

    left_out = left_out_settings_message(run["settings"] or {})
    if left_out:
        logging.info(f"run {run_id}: {left_out}")

    owns_lock = lock_connection is None
    if owns_lock:
        lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
        if error:
            return (None, error)
    try:
        error = cleared_run_error(pool, run_id)
        if error:
            return (None, error)
        requeued, error = requeue_working(pool, run_id)
        if error:
            return (None, error)
        lookup_state = "on"
        if not lookup_enabled:
            lookup_state = "off"
        logging.info(f"run {run_id}: {requeued} working jobs back in the queue, expert {expert}, "
                     f"email lookup {lookup_state}")

        return runner.run_workers(pool, mistral_client, openrouter_client, prompts, expert, run_id,
                                  workers, lookup_enabled, prompt_change == "redo", max_cost,
                                  lock_connection=lock_connection)
    finally:
        if owns_lock:
            release_run_lock(lock_connection)


def run_pipeline(pool: ConnectionPool, service: Resource, mistral_client: Mistral,
                 openrouter_client: OpenAI, link: str, expert: str, input_tab: str | None,
                 output_tab: str | None, start_row: int, limit: int | None, lookup_enabled: bool,
                 prompt_change: str, dry_run: bool, max_cost: float | None,
                 workers: int, skip_done_tabs: list[str] | None = None,
                 claims_filter: bool = False) -> tuple[dict | None, str | None]:
    """Open the sheet, queue the selected rows, and process them with parallel workers.

    prompt_change is "stop" (refuse to start if any row was made with another prompt version), "redo" or
    "keep". A dry run reads the sheet and the store, logs the plan and stops before a run is created. The
    results stay in the database for the export. max_cost stops claiming new jobs once that many dollars
    are spent.

    skip_done_tabs leaves out the complaints those tabs already answered, and claims_filter reads only
    the rows the sheet's Claims column says can fit, never paying OCR for the unlikely ones. Both are
    off by default and change nothing when off.

    Returns (summary, None), or (None, error) when the run cannot start or the database fails.
    """

    prompts, error = load_prompts(expert)
    if error:
        return (None, error)

    claims = None
    if claims_filter:
        claims, error = load_claims_filter(expert)
        if error:
            return (None, error)

    prepared, error = prepare_sheet(service, link, input_tab, output_tab, start_row, limit,
                                    done_tabs=skip_done_tabs, fit_field=prompts["fit_field"],
                                    claims_filter=claims)
    if error:
        return (None, error)
    sheet_id = prepared["sheet_id"]
    input_tab = prepared["input_tab"]
    selected = prepared["selected"]

    left_out = {}
    if skip_done_tabs:
        left_out["already_done"] = prepared["already_done"]
    if claims_filter:
        left_out["to_read"] = prepared["to_read"]
        left_out["native_only"] = prepared["native_only"]
        left_out["left_out_by_claims"] = prepared["left_out_by_claims"]

    if skip_done_tabs or claims_filter:
        logging.info(f"{prepared['links_total']} rows in the tab with a link")
    if skip_done_tabs:
        logging.info(f"{prepared['already_done']} already done in "
                     f"{', '.join(prepared['done_tabs_used'])}")
    if claims_filter:
        logging.info(f"{prepared['to_read']} to read, {prepared['native_only']} native text only, "
                     f"{prepared['left_out_by_claims']} left out by claims")

    if not selected and left_out:
        logging.info("nothing left to do: no row of the tab is left to run")
        return ({"rows": 0, "nothing_to_do": True, **left_out}, None)

    lookup_state = "on"
    if not lookup_enabled:
        lookup_state = "off"
    logging.info(f"{len(selected)} rows to process from {input_tab}, expert {expert}, email lookup {lookup_state}")

    statuses = plan_rows(pool, selected, expert, prompts["expert_version"], lookup_enabled,
                         prompts["lookup_rule"], NON_PDF_HOSTS, prompts["fit_field"])
    counts = count_statuses(statuses)
    lanes = []
    for row in selected:
        lanes.append(prepared["lanes"].get(row["row_index"], READ))
    estimate = estimate_cost_lanes(statuses, lanes, prompt_change, ESTIMATED_COST_PER_ROW,
                                   ESTIMATED_LLM_COST_PER_ROW)
    logging.info(plan_message(counts, prompts["expert_version"], prompt_change, estimate))
    paid = paid_rows(counts, prompt_change)
    _, month_error = check_month(pool, expire_holds=not dry_run)
    if month_error:
        if not dry_run and paid > 0:
            return (None, month_error)
        if dry_run:
            logging.warning(f"a real run would stop here: {month_error}")
        else:
            logging.warning(f"{month_error}; every selected row is cached, so this run makes "
                            "no paid calls")
    stop_error = prompt_change_error(counts, prompt_change)
    if dry_run:
        if stop_error:
            logging.warning(f"a real run would stop here: {stop_error}")
        return ({"dry_run": True, **counts, "estimated_cost_usd": round(estimate, 4), **left_out}, None)
    if stop_error:
        return (None, stop_error)

    settings = {
        "lookup_enabled": lookup_enabled,
        "prompt_change": prompt_change,
        "workers": workers,
        "max_cost": max_cost,
        **left_out,
    }
    if skip_done_tabs:
        settings["skip_done_tabs"] = prepared["done_tabs_used"]
    if claims_filter:
        settings["claims_filter"] = True
    run_id, error = create_run(pool, sheet_id, input_tab, output_tab, expert, settings)
    if error:
        return (None, error)
    if prepared["no_ocr_rows"]:
        added, error = add_jobs(pool, run_id, selected, no_ocr_rows=prepared["no_ocr_rows"])
    else:
        added, error = add_jobs(pool, run_id, selected)
    if error:
        return (None, error)
    logging.info(f"run {run_id}: {added} jobs added")

    return runner.run_workers(pool, mistral_client, openrouter_client, prompts, expert, run_id,
                              workers, lookup_enabled, prompt_change == "redo", max_cost)
