"""Run a whole week from the job board.

The week tab lists one file per expert. This module reads it once, runs every NOT STARTED
file through the pipeline (several files at the same time), and keeps STATUS, Progress and
Output up to date. Board logic lives in board.py; this file talks to Sheets and the database.

The Google Sheets client is not thread safe. The board is written through one service behind
a lock, and each file slot in --files has its own service.
"""

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from googleapiclient.discovery import Resource
from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment import board
from enrichment.config import (
    BOARD_OUTPUT_TAB,
    BOARD_PROGRESS_EVERY_JOBS,
    BOARD_STATUS_DONE,
    BOARD_STATUS_ERROR,
    BOARD_STATUS_RUNNING,
    COMPLAINT_LINK_COLUMN,
    ESTIMATED_COST_PER_ROW,
    EXPERT_MAP_PATH,
    NON_PDF_HOSTS,
    PROMPTS_DIR,
)
from enrichment.export import export_run
from enrichment.job_queue import add_jobs, create_run, set_run_output_tab
from enrichment.pipeline import load_prompts, open_sheet, plan_rows, select_rows
from enrichment.run_plan import count_statuses, estimate_cost
from enrichment.runner import CostGate, run_workers
from enrichment.sheets import (
    get_sheet_links,
    get_sheet_values,
    get_tabs,
    quote_tab,
    rows_to_dicts,
    update_cell,
    update_row,
)


def read_expert_map(path: str) -> tuple[dict | None, str | None]:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return (None, f"read expert map {path}: {e}")
    return board.parse_expert_map(text)


def prompt_keys(prompt_dir: str) -> tuple[set | None, str | None]:
    """The expert keys that have a prompt file, which is what a map entry may point to."""

    try:
        names = os.listdir(prompt_dir)
    except OSError as e:
        return (None, f"read prompts {prompt_dir}: {e}")
    return ({name[:-4] for name in names if name.endswith(".txt")}, None)


def open_complaints(service: Resource, file_row: dict) -> tuple[dict | None, str | None]:
    """Open the input sheet of a board row, read its first tab and select its complaint rows."""

    sheet, error = open_sheet(service, file_row["file_link"], None)
    if error:
        return (None, f"board: {error}")
    sheet_id = sheet["sheet_id"]
    input_tab = sheet["input_tab"]

    values, error = get_sheet_values(service, sheet_id, quote_tab(input_tab))
    if error:
        return (None, f"board: read {input_tab}: {error}")
    rows, error = rows_to_dicts(values)
    if error:
        return (None, f"board: input tab {input_tab}: {error}")
    if COMPLAINT_LINK_COLUMN not in values[0]:
        return (None, f"board: input tab {input_tab} has no {COMPLAINT_LINK_COLUMN!r} column")

    selected = select_rows(rows, COMPLAINT_LINK_COLUMN, 2, None)
    return ({"sheet_id": sheet_id, "input_tab": input_tab, "selected": selected}, None)


def plan_file(pool: ConnectionPool, service: Resource, file_row: dict,
              lookup_enabled: bool, prompt_change: str) -> tuple[dict | None, str | None]:
    """What running one file would cost, from the store only. Free, used by --dry-run."""

    opened, error = open_complaints(service, file_row)
    if error:
        return (None, error)

    prompts, error = load_prompts(file_row["prompt_key"])
    if error:
        return (None, f"board: {error}")

    statuses = plan_rows(pool, opened["selected"], file_row["prompt_key"],
                         prompts["expert_version"], lookup_enabled,
                         prompts["lookup_rule"], NON_PDF_HOSTS)
    counts = count_statuses(statuses)
    estimate = estimate_cost(counts, prompt_change, ESTIMATED_COST_PER_ROW)
    return ({"rows": len(opened["selected"]), "counts": counts, "estimate": estimate}, None)


def fail_file(file_row: dict, columns: dict, write_cell, message: str, run_id: int | None,
              rows: int, cost: float) -> dict:
    """Mark one board row as ERROR and say how to continue the run it made."""

    row_index = file_row["row_index"]
    write_cell(row_index, columns["status"], BOARD_STATUS_ERROR)
    write_cell(row_index, columns["progress"], board.progress_error(message, run_id))
    logging.error(f"board: row {row_index}: {message}")
    return {"row_index": row_index, "status": "error", "run_id": run_id,
            "rows": rows, "cost_usd": cost, "error": message}


def run_file(pool: ConnectionPool, service: Resource, mistral_client: Mistral,
             openrouter_client: OpenAI, file_row: dict, columns: dict, write_cell,
             workers: int, lookup_enabled: bool, prompt_change: str, max_cost: float | None,
             gate: CostGate, output_dir: str) -> dict:
    """Run one board row: plan it, STATUS IN PROGRESS, its own run, export, then DONE or ERROR."""

    row_index = file_row["row_index"]
    expert = file_row["prompt_key"]

    prompts, error = load_prompts(expert)
    if error:
        return fail_file(file_row, columns, write_cell, f"board: {error}", None, 0, 0.0)

    opened, error = open_complaints(service, file_row)
    if error:
        return fail_file(file_row, columns, write_cell, error, None, 0, 0.0)
    sheet_id = opened["sheet_id"]
    selected = opened["selected"]

    statuses = plan_rows(pool, selected, expert, prompts["expert_version"], lookup_enabled)
    counts = count_statuses(statuses)
    if prompt_change == "stop" and counts["prompt changed"] > 0:
        message = board.progress_prompt_changed(counts["prompt changed"])
        write_cell(row_index, columns["progress"], message)
        logging.warning(f"board: row {row_index}: {message}")
        return {"row_index": row_index, "status": "prompt_changed", "run_id": None,
                "rows": 0, "cost_usd": 0.0, "error": None}

    write_cell(row_index, columns["status"], BOARD_STATUS_RUNNING)
    write_cell(row_index, columns["progress"], board.progress_starting())

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return fail_file(file_row, columns, write_cell, f"board: {error}", None, 0, 0.0)
    titles = []
    for tab in tabs:
        titles.append(tab["title"])
    output_nonempty = False
    if BOARD_OUTPUT_TAB in titles:
        values, error = get_sheet_values(service, sheet_id, quote_tab(BOARD_OUTPUT_TAB))
        if error:
            return fail_file(file_row, columns, write_cell, f"board: read {BOARD_OUTPUT_TAB}: {error}",
                             None, 0, 0.0)
        output_nonempty = board.tab_has_content(values)

    settings = {
        "lookup_enabled": lookup_enabled,
        "prompt_change": prompt_change,
        "workers": workers,
        "max_cost": max_cost,
    }
    run_id, error = create_run(pool, sheet_id, opened["input_tab"], BOARD_OUTPUT_TAB, expert, settings)
    if error:
        return fail_file(file_row, columns, write_cell, error, None, 0, 0.0)

    tab_name = board.output_tab_name(titles, output_nonempty, run_id)
    if tab_name != BOARD_OUTPUT_TAB:
        _, error = set_run_output_tab(pool, run_id, tab_name)
        if error:
            return fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0)

    added, error = add_jobs(pool, run_id, selected)
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0)
    logging.info(f"board: row {row_index}: run {run_id}, {added} jobs, output tab {tab_name!r}")
    write_cell(row_index, columns["progress"], board.progress_running(run_id, 0, len(selected)))

    def on_progress(done: int, total: int) -> None:
        if done % BOARD_PROGRESS_EVERY_JOBS == 0:
            write_cell(row_index, columns["progress"], board.progress_running(run_id, done, total))

    summary, error = run_workers(
        pool, mistral_client, openrouter_client, prompts, expert, run_id, workers,
        lookup_enabled, prompt_change == "redo", max_cost, on_progress=on_progress, gate=gate,
    )
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0)

    cost = summary["cost_usd"]
    if summary["stopped_early"]:
        write_cell(row_index, columns["progress"],
                   board.progress_stopped(run_id, summary["processed"], len(selected)))
        logging.warning(f"board: row {row_index}: stopped at the cost limit, run {run_id}")
        return {"row_index": row_index, "status": "stopped", "run_id": run_id,
                "rows": summary["processed"], "cost_usd": cost, "error": None}

    result, error = export_run(service, pool, run_id, output_dir)
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, len(selected), cost)

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return fail_file(file_row, columns, write_cell, f"board: {error}", run_id, len(selected), cost)

    gid = None
    for tab in tabs:
        if tab["title"] == result["tab"]:
            gid = tab["sheetId"]

    write_cell(row_index, columns["status"], BOARD_STATUS_DONE)
    write_cell(row_index, columns["progress"], board.progress_done(run_id, len(selected), cost))
    if gid is not None:
        write_cell(row_index, columns["output"], board.output_link(sheet_id, gid))
    else:
        logging.warning(f"board: row {row_index}: tab {result['tab']!r} not found after export, "
                        "no Output link")
    logging.info(f"board: row {row_index}: run {run_id} done, {len(selected)} rows, ${cost:.4f}")
    return {"row_index": row_index, "status": "done", "run_id": run_id,
            "rows": len(selected), "cost_usd": cost, "error": None}


def dry_run_board(pool: ConnectionPool, file_services: list[Resource], runnable: list[dict],
                  skipped: list[dict], lookup_enabled: bool,
                  prompt_change: str) -> tuple[dict | None, str | None]:
    """Read every runnable file, log what it would cost, and write nothing anywhere."""

    total_rows = 0
    total_cached = 0
    total_new = 0
    total_prompt_changed = 0
    total_no_pdf = 0
    total_cost = 0.0
    errors = 0
    would_stay_not_started = []

    for position, file_row in enumerate(runnable):
        service = file_services[position % len(file_services)]
        plan, error = plan_file(pool, service, file_row, lookup_enabled, prompt_change)
        if error:
            errors += 1
            logging.error(f"row {file_row['row_index']}: {error}")
            continue
        total_rows += plan["rows"]
        total_cached += plan["counts"]["cached"]
        total_new += plan["counts"]["new"]
        total_prompt_changed += plan["counts"]["prompt changed"]
        total_no_pdf += plan["counts"]["no pdf"]
        total_cost += plan["estimate"]
        if prompt_change == "stop" and plan["counts"]["prompt changed"] > 0:
            would_stay_not_started.append(file_row)
        logging.info(board.format_plan(file_row, plan["counts"], plan["estimate"]))

    if would_stay_not_started:
        rows = ", ".join(f"row {file_row['row_index']}" for file_row in would_stay_not_started)
        logging.warning(f"board: a real run would leave {len(would_stay_not_started)} files "
                        f"NOT STARTED ({rows}); use --redo-changed (paid) or --keep-old (free)")

    summary = {
        "dry_run": True,
        "files": len(runnable),
        "rows": total_rows,
        "cached": total_cached,
        "new": total_new,
        "prompt_changed": total_prompt_changed,
        "no_pdf": total_no_pdf,
        "would_stay_not_started": len(would_stay_not_started),
        "skipped": len(skipped),
        "errors": errors,
        "estimated_cost_usd": round(total_cost, 4),
    }
    logging.info(f"board: {len(runnable)} files, {total_rows} rows, {total_cached} cached, "
                 f"{total_new} new, {total_prompt_changed} prompt changed, "
                 f"{total_no_pdf} no pdf, about ${total_cost:.2f}")
    return (summary, None)


def board_columns(headers: list[str]) -> dict:
    return {
        "status": board.header_index(headers, board.STATUS_HEADER),
        "progress": board.header_index(headers, board.PROGRESS_HEADER),
        "output": board.header_index(headers, board.OUTPUT_HEADER),
    }


def run_board(pool: ConnectionPool, board_service: Resource, file_services: list[Resource],
              mistral_client: Mistral, openrouter_client: OpenAI, link: str, output_dir: str,
              workers: int, max_cost: float | None, dry_run: bool,
              lookup_enabled: bool, prompt_change: str) -> tuple[dict | None, str | None]:
    """Read the week tab, run every waiting file, and leave the board up to date.

    Returns (summary, None) or (None, error) when the board itself cannot be read or set up.
    A file that fails only marks its row ERROR; the other files keep running.
    """

    expert_map, error = read_expert_map(EXPERT_MAP_PATH)
    if error:
        return (None, f"board: {error}")
    keys, error = prompt_keys(os.path.join(PROMPTS_DIR, "experts"))
    if error:
        return (None, f"board: {error}")

    sheet, error = open_sheet(board_service, link, None)
    if error:
        return (None, f"board: {error}")
    sheet_id = sheet["sheet_id"]
    tab = sheet["input_tab"]

    values, error = get_sheet_values(board_service, sheet_id, quote_tab(tab))
    if error:
        return (None, f"board: read {tab}: {error}")
    links, error = get_sheet_links(board_service, sheet_id, quote_tab(tab))
    if error:
        return (None, f"board: read links in {tab}: {error}")

    rows, error = board.parse_board(values, links, expert_map, keys)
    if error:
        return (None, f"board: {error}")

    skipped = []
    runnable = []
    for row in rows:
        if row["skip_reason"]:
            skipped.append(row)
            logging.info(f"skip row {row['row_index']}: {row['skip_reason']}")
        else:
            runnable.append(row)
    logging.info(f"board {sheet_id}, tab {tab!r}: {len(runnable)} files to run, "
                 f"{len(skipped)} rows skipped")

    if dry_run:
        return dry_run_board(pool, file_services, runnable, skipped, lookup_enabled, prompt_change)

    lock = threading.Lock()

    def write_cell(row_index: int, column_index: int | None, value: str) -> None:
        if column_index is None:
            return
        with lock:
            _, error = update_cell(board_service, sheet_id, tab, row_index, column_index, value)
        if error:
            logging.error(f"board: row {row_index}: {error}")

    headers = board.header_with_board_columns(values[0])
    if headers != values[0]:
        _, error = update_row(board_service, sheet_id, tab, 1, headers)
        if error:
            return (None, f"board: write header: {error}")
    columns = board_columns(headers)

    gate = CostGate(max_cost)
    results = []
    results_lock = threading.Lock()
    start = {"index": 0, "left": 0}
    start_lock = threading.Lock()

    def next_file() -> dict | None:
        """The next waiting row in board order, unless the board's cost limit is reached."""

        with start_lock:
            if start["index"] >= len(runnable):
                return None
            if gate.reached(gate.total()):
                start["left"] = len(runnable) - start["index"]
                start["index"] = len(runnable)
                return None
            file_row = runnable[start["index"]]
            start["index"] += 1
            return file_row

    def slot(index: int) -> None:
        service = file_services[index]
        while True:
            file_row = next_file()
            if file_row is None:
                return
            result = run_file(pool, service, mistral_client, openrouter_client, file_row, columns,
                              write_cell, workers, lookup_enabled, prompt_change, max_cost, gate,
                              output_dir)
            with results_lock:
                results.append(result)

    with ThreadPoolExecutor(max_workers=len(file_services)) as executor:
        futures = [executor.submit(slot, index) for index in range(len(file_services))]
        for future in futures:
            future.result()

    counts = {"done": 0, "errors": 0, "stopped": 0, "prompt_changed": 0, "rows": 0}
    for result in results:
        if result["status"] == "done":
            counts["done"] += 1
        elif result["status"] == "error":
            counts["errors"] += 1
        elif result["status"] == "stopped":
            counts["stopped"] += 1
        elif result["status"] == "prompt_changed":
            counts["prompt_changed"] += 1
        counts["rows"] += result["rows"]

    cost = gate.total()
    summary = {
        "files": len(runnable),
        "done": counts["done"],
        "errors": counts["errors"],
        "stopped": counts["stopped"],
        "prompt_changed": counts["prompt_changed"],
        "skipped": len(skipped),
        "left_not_started": start["left"],
        "rows": counts["rows"],
        "cost_usd": round(cost, 4),
    }
    logging.info(f"board: {counts['done']} files done, {counts['errors']} errors, "
                 f"{counts['stopped']} stopped at the cost limit, "
                 f"{counts['prompt_changed']} left NOT STARTED by prompt, "
                 f"{len(skipped)} rows skipped, {start['left']} files not started, "
                 f"{counts['rows']} rows, ${cost:.2f}")
    return (summary, None)
