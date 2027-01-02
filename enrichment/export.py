import csv
import hashlib
import io
import json
import logging
import os

import psycopg
from googleapiclient.discovery import Resource
from psycopg_pool import ConnectionPool

from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    EMAIL_LOOKUP_RULES_PATH,
    MATCH_RUN_EXPERT,
    NOT_FIT_TAB_PATTERN,
    OUTPUT_TAB_PATTERN,
    RETRY_NO_PDF_STEPS,
    RETRY_OUTPUT_TAB_PATTERN,
)
from enrichment.format_output import (
    MATCH_COLUMNS,
    SPEC_COLUMNS,
    build_output_rows,
    default_columns,
    format_value,
)
from enrichment.job_queue import (
    clear_retry_guard,
    get_run,
    run_jobs,
    set_run_output_tab,
)
from enrichment.lookup_rules import (
    case_wants_lookup,
    load_lookup_rules,
    rule_for_expert,
)
from enrichment.not_fit import not_fit_table, split_not_fit
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.screening_store import load_usable_experts
from enrichment.sheets import (
    clear_range,
    get_sheet_values,
    get_tabs,
    leftover_ranges,
    quote_tab,
    write_table,
)


def build_table(output_rows: list[dict]) -> tuple[list[str], list[list]]:
    """Turn output row dicts into one table: default columns first, then any extra by name.

    Every row has all default columns even when only a failed row is present, so every run's tab
    starts with the same columns in the same order. jsonb does not keep key order, which is why the
    order comes from format_output.default_columns, not from the row dicts. The columns of the general
    campaign and the match run's follow the defaults in the order of SPEC_COLUMNS and MATCH_COLUMNS, so a whole match run reads the same way every
    time; every other extra is sorted by name after them.
    """

    if not output_rows:
        return ([], [])

    header = default_columns()
    present = set()
    for output_row in output_rows:
        present.update(output_row.keys())
    for column in SPEC_COLUMNS + MATCH_COLUMNS:
        if column in present and column not in header:
            header.append(column)

    extras = []
    for output_row in output_rows:
        for column in output_row:
            if column not in header and column not in extras:
                extras.append(column)
    header.extend(sorted(extras))

    rows = []
    for output_row in output_rows:
        row = []
        for column in header:
            row.append(format_value(output_row.get(column, "")))
        rows.append(row)

    return (header, rows)


def table_to_csv(header: list[str], rows: list[list]) -> str:
    """The whole table as CSV text with \\n line endings."""

    if not header:
        return ""

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


def cell_text(value: object) -> str:
    """A value as Sheets shows it: a whole number has no decimals there, so 400000.0 reads 400000."""

    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def table_text(header: list[str], rows: list[list]) -> list[list[str]]:
    """The table as strings, with trailing blank cells and trailing blank rows ignored."""

    text = []
    for row in [header] + rows:
        cells = [cell_text(value) for value in row]
        while cells and cells[-1] == "":
            cells.pop()
        text.append(cells)
    while text and not text[-1]:
        text.pop()
    return text


def sheet_table_text(values: list[list]) -> list[list[str]]:
    """The text of a tab read from Sheets."""

    if not values:
        return []
    return table_text(values[0], values[1:])


def table_fingerprint(header: list[str], rows: list[list]) -> str:
    return hashlib.sha256(json.dumps(table_text(header, rows)).encode("utf-8")).hexdigest()


def text_fingerprint(text: list[list[str]]) -> str:
    return hashlib.sha256(json.dumps(text).encode("utf-8")).hexdigest()


def retry_tab_name(titles: list[str], run_id: int) -> str:
    """The first free retry tab name for a run."""

    attempt = 1
    while RETRY_OUTPUT_TAB_PATTERN.format(run_id=run_id, attempt=attempt) in titles:
        attempt += 1
    return RETRY_OUTPUT_TAB_PATTERN.format(run_id=run_id, attempt=attempt)


def table_of_run(pool: ConnectionPool, run_id: int) -> tuple[list[str] | None, list[list] | None, str | None]:
    """The table a run would export now, built from the rows stored in the database."""

    run, error = get_run(pool, run_id)
    if error:
        return (None, None, error)
    if run is None:
        return (None, None, f"export: run {run_id} not found")
    if run["cleared_at"] is not None:
        return (None, None, f"export: run {run_id} was cleared after 90 days, its answers are gone")
    jobs, error = run_jobs(pool, run_id)
    if error:
        return (None, None, error)
    fresh, error = get_run(pool, run_id)
    if error:
        return (None, None, error)
    if fresh is None:
        return (None, None, f"export: run {run_id} not found")
    if fresh["cleared_at"] is not None:
        return (None, None, f"export: run {run_id} was cleared after 90 days, its answers are gone")
    output_rows, error = run_output_rows(run, jobs)
    if error:
        return (None, None, error)
    header, rows = build_table(output_rows)
    return (header, rows, None)


def save_csv(path: str, text: str) -> tuple[str | None, str | None]:
    """Write the CSV atomically. Returns (path, None) or (None, error)."""

    folder = os.path.dirname(path)
    temp_path = f"{path}.tmp"

    try:
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(temp_path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        # A crash mid-write leaves only the .tmp file, never a half written export
        os.replace(temp_path, path)
        return (path, None)
    except OSError as e:
        logging.error(f"Error writing CSV file {path}: {e}")
        return (None, f"export: {e}")


def output_rows_from_jobs(expert: str, jobs: list[dict]) -> list[dict]:
    """All output rows of a run in row order.

    A job that a worker crashed on has no output_rows but an error, so it still gets one row with
    its input row and the error. A job that was never claimed (a stopped run) has neither and is
    left out, because it was never processed. A crashed job of a match run has no expert of its
    own, so its row says empty rather than the run's name.
    """

    output_rows = []
    for job in jobs:
        if job["output_rows"] is not None:
            output_rows.extend(job["output_rows"])
        elif job["error"]:
            pdf_result = {"text": "", "source": "", "error": None}
            row_expert = "" if expert == MATCH_RUN_EXPERT else expert
            output_rows.extend(build_output_rows(
                row_expert, job["input_row"], COMPLAINT_LINK_COLUMN, pdf_result, None, job["error"],
            ))
    return output_rows


def has_no_pdf(output_row: dict) -> bool:
    """True for the row of a link whose PDF never came back: nothing to extract or enrich there."""

    return str(output_row.get("download_error") or "").startswith(RETRY_NO_PDF_STEPS)


def home_expert_rows(output_rows: list[dict], home_expert: str, rule: dict) -> list[dict]:
    """The rows a file searched for one expert shows: that expert's fits only, without match columns.

    The client reads such a tab as that expert's results, so another expert's fit would read as
    this expert's, and a not fit is not needed there at all (user, 2026-12-13). A row of the home
    expert is kept when its rule (the email lookup rule: strong or possible fit, the expert's own
    fit words, or every row for an expert without a fit label) calls it a fit, or when it failed,
    so an unjudged complaint never disappears. A complaint without a row of the home expert keeps
    its rows with no expert (the error row of a scan that could not be read). A link without a PDF
    is never shown. Everything left out stays in the database. The input rows are not changed.
    """

    answered = set()
    for output_row in output_rows:
        if output_row.get("expert") == home_expert:
            answered.add(output_row.get("row_index"))

    kept = []
    for output_row in output_rows:
        if has_no_pdf(output_row):
            continue
        expert = output_row.get("expert") or ""
        failed = bool(output_row.get("extract_error") or output_row.get("download_error"))
        if expert == home_expert:
            keep = failed or case_wants_lookup(rule, output_row)
        else:
            keep = expert == "" and output_row.get("row_index") not in answered
        if keep:
            row = {}
            for column, value in output_row.items():
                if column not in MATCH_COLUMNS:
                    row[column] = value
            kept.append(row)
    return kept


def run_output_rows(run: dict, jobs: list[dict]) -> tuple[list[dict] | None, str | None]:
    """The rows a run exports. A match run never shows a link without a PDF (user, 2026-12-13), and
    one with a home expert shows only that expert's fits. A run over a screened sheet shows no expert
    that was ruled out: those go to a tab of their own (user, 2026-12-24)."""

    output_rows = output_rows_from_jobs(run["expert"], jobs)
    if run["expert"] != MATCH_RUN_EXPERT:
        return (output_rows, None)
    settings = run.get("settings") or {}
    if settings.get("screened"):
        rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
        if error:
            return (None, f"export: {error}")
        return (split_not_fit(output_rows, rules)[0], None)
    home_expert = settings.get("home_expert")
    if not home_expert:
        with_pdf = []
        for output_row in output_rows:
            if not has_no_pdf(output_row):
                with_pdf.append(output_row)
        return (with_pdf, None)
    rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
    if error:
        return (None, f"export: {error}")
    return (home_expert_rows(output_rows, home_expert, rule_for_expert(rules, home_expert)), None)


def export_not_fits(service: Resource, pool: ConnectionPool, run: dict, jobs: list[dict],
                    output_dir: str) -> tuple[dict | None, str | None]:
    """Write what a screened run ruled out, and why, to a new tab and a CSV. An earlier tab is kept.

    Returns ({"not_fit_rows", "not_fit_tab"}, None), the tab None when nothing was ruled out.
    """

    run_id = run["id"]
    rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
    if error:
        return (None, f"export: {error}")
    experts, error = load_usable_experts(pool)
    if error:
        return (None, error)
    names = {}
    for expert in experts:
        for key in expert["prompts"]:
            names[key] = expert["name"]
    case_names = {}
    for job in jobs:
        case_names[job["input_row"]["row_index"]] = job["input_row"].get("Case Name")

    header, rows = not_fit_table(output_rows_from_jobs(run["expert"], jobs), rules, names, case_names)
    if not rows:
        return ({"not_fit_rows": 0, "not_fit_tab": None}, None)
    _, error = save_csv(os.path.join(output_dir, f"run_{run_id}_not_fit.csv"), table_to_csv(header, rows))
    if error:
        return (None, error)

    tabs, error = get_tabs(service, run["sheet_id"])
    if error:
        return (None, f"export: {error}")
    titles = [entry["title"] for entry in tabs]
    first = NOT_FIT_TAB_PATTERN.format(run_id=run_id)
    tab = first
    number = 1
    while tab in titles:
        number += 1
        tab = f"{first} ({number})"
    _, error = write_table(service, run["sheet_id"], tab, header, rows)
    if error:
        return (None, error)
    logging.info(f"run {run_id}: {len(rows)} ruled out in tab {tab!r}")
    return ({"not_fit_rows": len(rows), "not_fit_tab": tab}, None)


def export_run(service: Resource, pool: ConnectionPool, run_id: int, output_dir: str,
               lock_connection: psycopg.Connection | None = None) -> tuple[dict | None, str | None]:
    """Write a run's output to a CSV and to its tab in the input sheet.

    The whole write is made under the run's advisory lock, so a purge cannot clear the run between
    the last cleared_at check and the sheet write. lock_connection is passed in when the caller
    already holds that lock (a retry or a board resume); then this function does not take it again.
    Returns ({"rows", "csv_path", "tab", "cells"}, None) or (None, error).
    """

    owns_lock = lock_connection is None
    if owns_lock:
        lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
        if error:
            if error.startswith("db:"):
                return (None, error)
            return (None, f"export: run {run_id} is being worked on by another process")
    try:
        return _export_run_locked(service, pool, run_id, output_dir)
    finally:
        if owns_lock:
            release_run_lock(lock_connection)


def _export_run_locked(service: Resource, pool: ConnectionPool, run_id: int,
                       output_dir: str) -> tuple[dict | None, str | None]:
    """The export itself, with the caller already holding the run lock.

    The CSV is saved before the sheet is written, so a sheet failure still leaves the CSV. A run
    without an output_tab uses OUTPUT_TAB_PATTERN.
    """

    run, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if run is None:
        return (None, f"export: run {run_id} not found")
    if run["cleared_at"] is not None:
        return (None, f"export: run {run_id} was cleared after 90 days, its answers are gone")

    jobs, error = run_jobs(pool, run_id)
    if error:
        return (None, error)
    fresh, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if fresh is None:
        return (None, f"export: run {run_id} not found")
    if fresh["cleared_at"] is not None:
        return (None, f"export: run {run_id} was cleared after 90 days, its answers are gone")

    output_rows, error = run_output_rows(run, jobs)
    if error:
        return (None, error)
    header, rows = build_table(output_rows)
    csv_path = os.path.join(output_dir, f"run_{run_id}.csv")
    saved_path, error = save_csv(csv_path, table_to_csv(header, rows))
    if error:
        return (None, error)

    tab = run["output_tab"]
    if tab is None:
        tab = OUTPUT_TAB_PATTERN.format(run_id=run_id)

    guard = (run["settings"] or {}).get("retry_guard")
    leftover = None
    if guard and guard.get("tab") == tab:
        tab, leftover, error = _guard_retry_tab(service, pool, run_id, run["sheet_id"], tab, guard)
        if error:
            return (None, error)

    cells, error = write_table(service, run["sheet_id"], tab, header, rows)
    if error:
        return (None, error)

    if leftover:
        # The tab held only our earlier table, so what the new table does not cover is stale
        for range_name in leftover_ranges(tab, len(rows) + 1, len(header), leftover["rows"],
                                          leftover["width"]):
            _, error = clear_range(service, run["sheet_id"], range_name)
            if error:
                return (None, f"export: {error}")

    if guard:
        _, clear_error = clear_retry_guard(pool, run_id)
        if clear_error:
            logging.warning(f"run {run_id}: retry guard not cleared: {clear_error}")

    result = {"rows": len(rows), "csv_path": saved_path, "tab": tab, "cells": cells}
    if (run["settings"] or {}).get("screened"):
        ruled_out, error = export_not_fits(service, pool, run, jobs, output_dir)
        if error:
            return (None, error)
        result.update(ruled_out)
    return (result, None)


def _guard_retry_tab(service: Resource, pool: ConnectionPool, run_id: int, sheet_id: str, tab: str,
                     guard: dict) -> tuple[str | None, dict | None, str | None]:
    """Keep the tab a retry protected when it still holds the table it had before the retry.

    Returns (tab, leftover, error). leftover is the size of the earlier table ({"rows", "width"},
    header included) when the tab is kept, so the export can clear what a smaller new table does
    not cover. A tab that was edited, sorted, or is gone is never touched: the retry goes to the
    next free retry tab instead, and the run's Output link follows it.
    """

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return (None, f"export: {error}")
    titles = []
    for entry in tabs:
        titles.append(entry["title"])

    reason = None
    leftover = None
    if tab not in titles:
        reason = f"tab {tab!r} is gone"
    else:
        values, read_error = get_sheet_values(service, sheet_id, quote_tab(tab))
        if read_error:
            reason = f"tab {tab!r} cannot be read: {read_error}"
        else:
            current = sheet_table_text(values)
            if text_fingerprint(current) != guard.get("fingerprint"):
                reason = f"tab {tab!r} was edited or sorted since the upload"
            else:
                width = 0
                for row in values:
                    width = max(width, len(row))
                leftover = {"rows": len(values), "width": width}

    if reason is None:
        return (tab, leftover, None)

    new_tab = retry_tab_name(titles, run_id)
    _, set_error = set_run_output_tab(pool, run_id, new_tab)
    if set_error:
        return (None, None, set_error)
    logging.warning(f"retry: run {run_id}: {reason}, exporting to a new tab {new_tab!r}")
    return (new_tab, None, None)
