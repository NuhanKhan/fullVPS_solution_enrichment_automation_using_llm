import logging
import os
import time

from googleapiclient.discovery import Resource
from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment import runner
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    EMAIL_LOOKUP_RULES_PATH,
    ESTIMATED_COST_PER_ROW,
    NON_PDF_HOSTS,
    ONELINER_FALLBACKS_PATH,
    PROMPTS_DIR,
)
from enrichment.email_lookup import fill_missing_emails
from enrichment.extract import extract_case
from enrichment.firm_contacts import fill_from_complaint, share_firm_contacts
from enrichment.format_output import build_output_rows
from enrichment.job_queue import add_jobs, create_run, get_run, requeue_working
from enrichment.lookup_rules import load_lookup_rules, rule_for_expert
from enrichment.oneliner_fallback import (
    FALLBACK_WARNING,
    load_fallbacks,
    resolve_one_liner,
    rules_for_expert,
)
from enrichment.pdf_text import get_pdf_text
from enrichment.prompt_template import load_prompt, prompt_version
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.run_plan import (
    count_statuses,
    estimate_cost,
    lookup_still_owed,
    plan_message,
    prompt_change_error,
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
    first = output_rows[0]
    return bool(first["download_error"] or first["extract_error"])


def row_error(output_rows: list[dict]) -> str | None:
    """The first real failure of the row, for jobs.error. A warning is not an error."""

    for output_row in output_rows:
        error = output_row.get("download_error") or output_row.get("extract_error")
        if error:
            return error
    return None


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

    one_liner, used_fallback = resolve_one_liner(extract, row_index, rules)
    warning = extract.get("extract_warning")
    if used_fallback:
        warning = FALLBACK_WARNING

    attorneys = share_firm_contacts(extract["attorneys"])
    attorneys = fill_from_complaint(attorneys)

    return {**extract, "outreach_one_liner": one_liner, "extract_warning": warning, "attorneys": attorneys}


def lookup_and_cache(pool: ConnectionPool, openrouter_client: OpenAI, prompts: dict, row_index: int,
                     entry: dict, lookup_enabled: bool, steps=NO_STEPS) -> tuple[dict, float]:
    """Run the email lookup on entry["extract"], then save the entry. Returns (extract, lookup cost)."""

    extract, cost, lookup_errors = fill_missing_emails(
        openrouter_client, prompts["lookup_system"], prompts["lookup_user"], entry["extract"], lookup_enabled,
        prompts["lookup_rule"], steps=steps,
    )
    for lookup_error in lookup_errors:
        logging.error(f"row {row_index}: {lookup_error}")

    # A failed lookup is not cached, so the next run tries it again
    if not lookup_errors:
        new_entry = {**entry, "cost": entry["cost"] + cost, "email_lookup": lookup_enabled, "extract": extract}
        _, error = save_extract(pool, new_entry)
        if error:
            logging.warning(f"row {row_index}: not cached: {error}")

    return (extract, cost)


def get_text(pool: ConnectionPool, mistral_client: Mistral, row_index: int, url: str,
             steps=NO_STEPS) -> dict:
    """get_pdf_text, but OCR text is kept by URL, so a scanned document is never OCR'd twice."""

    started = time.monotonic()
    started_at = now_utc()
    stored, error = load_ocr_text(pool, url)
    if error:
        logging.warning(f"row {row_index}: unreadable OCR text, reading the PDF again: {error}")
    if stored:
        steps.record("ocr", "skipped", started_at, elapsed_ms(started), 0.0, "saved text reused")
        logging.info(f"row {row_index}: OCR text reused, no OCR paid")
        return {"text": stored["text"], "source": "ocr", "error": None, "cost": 0.0}

    pdf_result = get_pdf_text(mistral_client, url, steps=steps)
    if pdf_result["source"] == "ocr" and not pdf_result["error"]:
        _, error = save_ocr_text(pool, url, pdf_result["text"], pdf_result["cost"])
        if error:
            logging.warning(f"row {row_index}: OCR text not kept: {error}")
    return pdf_result


def use_cached(pool: ConnectionPool, openrouter_client: OpenAI, prompts: dict, expert: str, row: dict,
               cached: dict, lookup_enabled: bool, steps=NO_STEPS) -> tuple[list[dict], float]:
    """Build the row from its stored entry. Only an owed email lookup is paid for."""

    row_index = row["row_index"]
    pdf_result = {"text": "", "source": cached["source"], "error": None, "cost": 0.0}
    entry = {**cached, "cost": cached.get("cost", 0.0)}

    if lookup_still_owed(cached, lookup_enabled, prompts["lookup_rule"]):
        logging.info(f"row {row_index}: cache hit, running the email lookup it skipped before")
        extract, cost = lookup_and_cache(pool, openrouter_client, prompts, row_index, entry, lookup_enabled,
                                         steps=steps)
        logging.info(f"row {row_index}: cost ${cost:.4f}")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, extract, None), cost)

    if cached.get("prompt_version") == prompts["expert_version"]:
        logging.info(f"row {row_index}: cache hit, no paid calls")
    else:
        logging.info(f"row {row_index}: cache hit from prompt {cached.get('prompt_version')}, kept (--keep-old)")
    return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, cached["extract"], None), 0.0)


def process_row(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI, prompts: dict,
                expert: str, row: dict, lookup_enabled: bool, redo_changed: bool,
                steps=NO_STEPS) -> tuple[list[dict], float]:
    """Run one input row end to end. Returns (output rows, dollars spent on this row).

    Never raises, a failure becomes an output row with the error. A cache hit costs 0.0, unless the
    row was cached with lookup off and lookup is now on, then only the lookup is paid for. A row made
    with another version of the prompt is extracted again only when redo_changed is set.

    steps records each finished step; NoSteps, the default, records nothing.
    """

    row_index = row["row_index"]
    url = row[COMPLAINT_LINK_COLUMN].strip()

    started = time.monotonic()
    started_at = now_utc()
    cached, error = load_extract(pool, expert, url)
    duration = elapsed_ms(started)
    if error:
        logging.warning(f"row {row_index}: could not read the cache, processing again: {error}")
    if cached:
        changed = row_status(cached, prompts["expert_version"], lookup_enabled,
                             prompts["lookup_rule"]) == "prompt changed"
        if not changed or not redo_changed:
            steps.record("cache", "ok", started_at, duration, 0.0, "saved answer used")
            return use_cached(pool, openrouter_client, prompts, expert, row, cached, lookup_enabled,
                              steps=steps)
        steps.record("cache", "skipped", started_at, duration, 0.0, "prompt changed")
        logging.info(f"row {row_index}: prompt changed since {cached.get('prompt_version')}, extracting again")
    else:
        steps.record("cache", "skipped", started_at, duration, 0.0, "no saved answer")

    pdf_result = get_text(pool, mistral_client, row_index, url, steps=steps)
    cost = pdf_result["cost"]
    if pdf_result["error"]:
        logging.error(f"row {row_index}: {pdf_result['error']}")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None, None), cost)
    logging.info(f"row {row_index}: {pdf_result['source']} text, {len(pdf_result['text'])} chars")

    started = time.monotonic()
    started_at = now_utc()
    extract, extract_cost, error = extract_case(openrouter_client, prompts["expert"], pdf_result["text"], row_index)
    duration = elapsed_ms(started)
    cost += extract_cost
    if error:
        steps.record("extract", "failed", started_at, duration, extract_cost, error)
        logging.error(f"row {row_index}: extract: {error} (${cost:.4f} spent)")
        return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None, error), cost)
    steps.record("extract", "ok", started_at, duration, extract_cost,
                 f"{extract.get('expert_fit')}, {len(extract['attorneys'])} attorneys")
    extract = correct_extract(extract, row_index, prompts["oneliner_rules"])
    logging.info(f"row {row_index}: {extract.get('expert_fit')}, {len(extract['attorneys'])} attorneys")
    if extract["extract_warning"]:
        logging.warning(f"row {row_index}: {extract['extract_warning']}, data kept")

    entry = {"url": url, "expert": expert, "prompt_version": prompts["expert_version"],
             "source": pdf_result["source"], "cost": cost, "extract": extract}
    extract, lookup_cost = lookup_and_cache(pool, openrouter_client, prompts, row_index, entry, lookup_enabled,
                                            steps=steps)
    cost += lookup_cost

    logging.info(f"row {row_index}: cost ${cost:.4f}")
    return (build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, extract, None), cost)


def plan_rows(pool: ConnectionPool, selected: list[dict], expert: str, current_version: str,
              lookup_enabled: bool, rule: dict | None = None,
              non_pdf_hosts: tuple = ()) -> list[str]:
    """What the run would do with each selected row, read from the store only. Free."""

    statuses = []
    for row in selected:
        url = row[COMPLAINT_LINK_COLUMN].strip()
        cached, _ = peek_extract(pool, expert, url)
        statuses.append(row_status(cached, current_version, lookup_enabled, rule, url, non_pdf_hosts))
    return statuses


def open_sheet(service: Resource, link: str, input_tab: str | None) -> tuple[dict | None, str | None]:
    """Turn the --link (and optional --input-tab) into {"sheet_id", "input_tab", "titles"}."""

    parsed, error = parse_sheet_link(link)
    if error:
        return (None, error)

    tabs, error = get_tabs(service, parsed["sheet_id"])
    if error:
        email, _ = get_service_account_email()
        return (None, f"cannot open the sheet ({error}). Is it shared with {email}?")

    tab, error = pick_input_tab(tabs, parsed["gid"], input_tab)
    if error:
        return (None, error)

    titles = []
    for entry in tabs:
        titles.append(entry["title"])
    return ({"sheet_id": parsed["sheet_id"], "input_tab": tab, "titles": titles}, None)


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
    if run["status"] == "finished" and not allow_finished:
        return (None, f"resume: run {run_id} is finished, nothing to do")
    if expert is not None and expert != run["expert"]:
        return (None, f"resume: run {run_id} was made with expert {run['expert']}, not {expert}")

    settings = run["settings"] or {}
    return ({"run": run, "lookup_enabled": settings.get("lookup_enabled", True),
             "prompt_change": settings.get("prompt_change", "stop")}, None)


def resume_run(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI, run_id: int,
               expert: str | None, workers: int, max_cost: float | None) -> tuple[dict | None, str | None]:
    """Continue a running or stopped run with the expert and settings stored on it. No sheet read.

    Every working job goes back in the queue right away, because this process holds the run lock:
    such a job belongs to a process that died. Then the workers continue the rest.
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

    lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
    if error:
        return (None, error)
    try:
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
        release_run_lock(lock_connection)


def run_pipeline(pool: ConnectionPool, service: Resource, mistral_client: Mistral,
                 openrouter_client: OpenAI, link: str, expert: str, input_tab: str | None,
                 output_tab: str | None, start_row: int, limit: int | None, lookup_enabled: bool,
                 prompt_change: str, dry_run: bool, max_cost: float | None,
                 workers: int) -> tuple[dict | None, str | None]:
    """Open the sheet, queue the selected rows, and process them with parallel workers.

    prompt_change is "stop" (refuse to start if any row was made with another prompt version), "redo" or
    "keep". A dry run reads the sheet and the store, logs the plan and stops before a run is created. The
    results stay in the database for the export. max_cost stops claiming new jobs once that many dollars
    are spent.

    Returns (summary, None), or (None, error) when the run cannot start or the database fails.
    """

    prompts, error = load_prompts(expert)
    if error:
        return (None, error)

    sheet, error = open_sheet(service, link, input_tab)
    if error:
        return (None, error)
    sheet_id = sheet["sheet_id"]
    input_tab = sheet["input_tab"]
    if output_tab is not None and input_tab == output_tab:
        return (None, f"input and output tab are both {input_tab!r}, the results would be appended to the input")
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

    selected = select_rows(rows, COMPLAINT_LINK_COLUMN, start_row, limit)
    lookup_state = "on"
    if not lookup_enabled:
        lookup_state = "off"
    logging.info(f"{len(selected)} rows to process from {input_tab}, expert {expert}, email lookup {lookup_state}")

    counts = count_statuses(plan_rows(pool, selected, expert, prompts["expert_version"], lookup_enabled,
                                      prompts["lookup_rule"], NON_PDF_HOSTS))
    estimate = estimate_cost(counts, prompt_change, ESTIMATED_COST_PER_ROW)
    logging.info(plan_message(counts, prompts["expert_version"], prompt_change, estimate))
    stop_error = prompt_change_error(counts, prompt_change)
    if dry_run:
        if stop_error:
            logging.warning(f"a real run would stop here: {stop_error}")
        return ({"dry_run": True, **counts, "estimated_cost_usd": round(estimate, 4)}, None)
    if stop_error:
        return (None, stop_error)

    settings = {
        "lookup_enabled": lookup_enabled,
        "prompt_change": prompt_change,
        "workers": workers,
        "max_cost": max_cost,
    }
    run_id, error = create_run(pool, sheet_id, input_tab, output_tab, expert, settings)
    if error:
        return (None, error)
    added, error = add_jobs(pool, run_id, selected)
    if error:
        return (None, error)
    logging.info(f"run {run_id}: {added} jobs added")

    return runner.run_workers(pool, mistral_client, openrouter_client, prompts, expert, run_id,
                              workers, lookup_enabled, prompt_change == "redo", max_cost)
