"""Run a whole week from the job board.

The week tab lists one file per expert. This module reads it once, runs every NOT STARTED
file through the pipeline (several files at the same time), and keeps STATUS, Progress and
Output up to date. Board logic lives in board.py; this file talks to Sheets and the database.

The Google Sheets client is not thread safe. The board is written through one service behind
a lock, and each file slot in --files has its own service. A resumed board run uses one service.
"""

import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import psycopg
from googleapiclient.discovery import Resource
from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment import board
from enrichment.budget import MonthBudget, check_month
from enrichment.config import (
    BOARD_OUTPUT_TAB,
    BOARD_PROGRESS_SECONDS,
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
from enrichment.job_queue import (
    add_jobs,
    create_run,
    requeue_working,
    run_progress,
    set_run_output_tab,
)
from enrichment.pipeline import (
    cleared_run_error,
    load_prompts,
    open_sheet,
    plan_rows,
    remaining_paid_work,
    resume_details,
    select_rows,
)
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.run_plan import count_statuses, estimate_cost, paid_rows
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


def now_seconds() -> float:
    return time.monotonic()


class ProgressWriter:
    """Writes one file's live Progress at most once per BOARD_PROGRESS_SECONDS.

    The start and final writes go through write_cell, which waits for the board lock. A live write
    never makes a worker wait: when the board lock is busy, try_write_cell returns False and this
    write is skipped. The next finished job tries again.
    """

    def __init__(self, write_cell: Callable[[int, int | None, str], None],
                 try_write_cell: Callable[[int, int | None, str], bool],
                 every_seconds: float = BOARD_PROGRESS_SECONDS,
                 clock: Callable[[], float] | None = None):
        self.write_cell = write_cell
        self.try_write_cell = try_write_cell
        self.every_seconds = every_seconds
        self.clock = clock if clock is not None else now_seconds
        self.last_write = 0.0

    def start(self, row_index: int, column: int | None, text: str) -> None:
        self.write_cell(row_index, column, text)
        self.last_write = self.clock()

    def live(self, row_index: int, column: int | None, text: str) -> bool:
        now = self.clock()
        if now - self.last_write < self.every_seconds:
            return False
        if not self.try_write_cell(row_index, column, text):
            return False
        self.last_write = now
        return True

    def finish(self, row_index: int, column: int | None, text: str) -> None:
        self.write_cell(row_index, column, text)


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
    return ({"sheet_id": sheet_id, "input_tab": input_tab, "titles": sheet["titles"],
             "selected": selected}, None)


def tabs_with_results(service: Resource, sheet_id: str, titles: list[str],
                      input_tab: str) -> list[str]:
    """The other tabs of a file whose header is a result header from an older system.

    Reads row 1 of every tab except the input tab. A tab that cannot be read is logged and
    left out: this check never fails a file.
    """

    found = []
    for title in titles:
        if title == input_tab:
            continue
        values, error = get_sheet_values(service, sheet_id, f"{quote_tab(title)}!1:1")
        if error:
            logging.warning(f"board: cannot read the header of tab {title!r}: {error}")
            continue
        if values and board.is_result_header(values[0]):
            found.append(title)
    return found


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
                         prompts["lookup_rule"], NON_PDF_HOSTS, prompts["fit_field"])
    counts = count_statuses(statuses)
    estimate = estimate_cost(counts, prompt_change, ESTIMATED_COST_PER_ROW)
    result_tabs = tabs_with_results(service, opened["sheet_id"], opened["titles"], opened["input_tab"])
    return ({"rows": len(opened["selected"]), "counts": counts, "estimate": estimate,
             "result_tabs": result_tabs}, None)


def fail_file(file_row: dict, columns: dict, write_cell, message: str, run_id: int | None,
              rows: int, cost: float) -> dict:
    """Mark one board row as ERROR and say how to continue the run it made."""

    row_index = file_row["row_index"]
    write_cell(row_index, columns["status"], BOARD_STATUS_ERROR)
    write_cell(row_index, columns["progress"], board.progress_error(message, run_id))
    logging.error(f"board: row {row_index}: {message}")
    return {"row_index": row_index, "status": "error", "run_id": run_id,
            "rows": rows, "cost_usd": cost, "error": message, "board": True}


def finish_file(pool: ConnectionPool, service: Resource, run_id: int, sheet_id: str, file_row: dict,
                columns: dict, write_cell, output_dir: str, summary: dict,
                lock_connection: psycopg.Connection | None = None) -> dict:
    """The end of a board file's run: cost stop, export, DONE, Progress, Output link or ERROR.

    Shared by the normal run and the resume, so the two cannot drift apart. The row count and the
    cost come from the run's jobs, so a resume reports the whole run, not only its own session.
    lock_connection is passed when the caller already holds the run lock, so the export does not
    take it again.
    """

    row_index = file_row["row_index"]
    progress, error = run_progress(pool, run_id)
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0)
    done = progress["done"]
    total = progress["queued"] + progress["working"] + progress["done"]
    cost = float(progress["cost"])

    if summary["stopped_early"]:
        limit = "cost limit"
        if summary.get("stopped_by") == "month":
            limit = "monthly limit"
        write_cell(row_index, columns["progress"], board.progress_stopped(run_id, done, total, limit))
        logging.warning(f"board: row {row_index}: stopped at the {limit}, run {run_id}")
        return {"row_index": row_index, "status": "stopped", "run_id": run_id,
                "rows": done, "cost_usd": cost, "error": None, "board": True}

    result, error = export_run(service, pool, run_id, output_dir, lock_connection=lock_connection)
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, done, cost)

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return fail_file(file_row, columns, write_cell, f"board: {error}", run_id, done, cost)

    gid = None
    for tab in tabs:
        if tab["title"] == result["tab"]:
            gid = tab["sheetId"]

    write_cell(row_index, columns["status"], BOARD_STATUS_DONE)
    write_cell(row_index, columns["progress"], board.progress_done(run_id, done, cost))
    if gid is not None:
        write_cell(row_index, columns["output"], board.output_link(sheet_id, gid))
    else:
        logging.warning(f"board: row {row_index}: tab {result['tab']!r} not found after export, "
                        "no Output link")
    logging.info(f"board: row {row_index}: run {run_id} done, {done} rows, ${cost:.4f}")
    return {"row_index": row_index, "status": "done", "run_id": run_id,
            "rows": done, "cost_usd": cost, "error": None, "board": True}


def run_file(pool: ConnectionPool, service: Resource, mistral_client: Mistral,
             openrouter_client: OpenAI, file_row: dict, columns: dict, write_cell,
             workers: int, lookup_enabled: bool, prompt_change: str, max_cost: float | None,
             gate: CostGate, output_dir: str, board_row: dict | None = None,
             try_write_cell=None) -> dict:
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

    statuses = plan_rows(pool, selected, expert, prompts["expert_version"], lookup_enabled,
                         fit_field=prompts["fit_field"])
    counts = count_statuses(statuses)
    if prompt_change == "stop" and counts["prompt changed"] > 0:
        message = board.progress_prompt_changed(counts["prompt changed"])
        write_cell(row_index, columns["progress"], message)
        logging.warning(f"board: row {row_index}: {message}")
        return {"row_index": row_index, "status": "prompt_changed", "run_id": None,
                "rows": 0, "cost_usd": 0.0, "error": None}

    if paid_rows(counts, prompt_change) > 0:
        _, month_error = check_month(pool)
        if month_error:
            if gate.month is not None:
                gate.month.mark_stopped("month", month_error)
            logging.warning(f"board: row {row_index}: {month_error}")
            return {"row_index": row_index, "status": "stopped", "run_id": None,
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
        "board": board_row,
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

    writer = ProgressWriter(write_cell, try_write_cell or write_cell)
    writer.start(row_index, columns["progress"], board.progress_running(run_id, 0, len(selected)))

    def on_progress(done: int, total: int) -> None:
        writer.live(row_index, columns["progress"], board.progress_running(run_id, done, total))

    summary, error = run_workers(
        pool, mistral_client, openrouter_client, prompts, expert, run_id, workers,
        lookup_enabled, prompt_change == "redo", max_cost, on_progress=on_progress, gate=gate,
    )
    if error:
        return fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0)

    return finish_file(pool, service, run_id, sheet_id, file_row, columns, write_cell,
                       output_dir, summary)


def resume_board_run(pool: ConnectionPool, service: Resource, mistral_client: Mistral,
                     openrouter_client: OpenAI, run_id: int, expert: str | None, workers: int,
                     max_cost: float | None, output_dir: str,
                     lock_connection: psycopg.Connection | None = None) -> tuple[dict | None, str | None]:
    """Continue a board file's run and keep its STATUS, Progress and Output up to date.

    The board tab is read once and the run's row is found by its EXPERT label and FILE link (the
    stored row when it still matches, else the single matching row). Working jobs go back in the
    queue right away, because this process holds the run lock. A run that is already finished (its
    export failed or the process died during it) goes straight to the shared end: no worker, no
    requeue, no paid call. When no row matches, or several do, the run still finishes and only the
    board is left alone: the board must never fail a run.

    lock_connection is passed in when a retry already holds the lock; then this function neither
    takes nor releases it, and the caller keeps it until the workers and export are done.
    """

    details, error = resume_details(pool, run_id, expert, allow_finished=True)
    if error:
        return (None, error)
    run = details["run"]
    stored = board.board_settings(run["settings"])
    if stored is None:
        return (None, f"resume: run {run_id} has no board row")

    finished = run["status"] == "finished"
    prompts = None
    if not finished:
        prompts, error = load_prompts(run["expert"])
        if error:
            return (None, error)
        paid, error = remaining_paid_work(pool, run_id, run["expert"], prompts,
                                          details["lookup_enabled"], details["prompt_change"])
        if error:
            return (None, error)
        _, month_error = check_month(pool)
        if month_error:
            if paid:
                return (None, month_error)
            logging.warning(f"{month_error}; every remaining row is cached, so this resume makes "
                            "no paid calls")

    owns_lock = lock_connection is None
    if owns_lock:
        lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
        if error:
            return (None, error)
    try:
        error = cleared_run_error(pool, run_id)
        if error:
            return (None, error)
        lock = threading.Lock()

        def write_cell(row_index: int | None, column_index: int | None, value: str) -> None:
            if row_index is None or column_index is None:
                return
            with lock:
                _, write_error = update_cell(service, stored["sheet_id"], stored["tab"],
                                             row_index, column_index, value)
            if write_error:
                logging.error(f"board: row {row_index}: {write_error}")

        def try_write_cell(row_index: int | None, column_index: int | None, value: str) -> bool:
            if row_index is None or column_index is None:
                return True
            if not lock.acquire(blocking=False):
                return False
            try:
                _, write_error = update_cell(service, stored["sheet_id"], stored["tab"],
                                             row_index, column_index, value)
            finally:
                lock.release()
            if write_error:
                logging.error(f"board: row {row_index}: {write_error}")
            return True

        columns = {"status": None, "progress": None, "output": None}
        row_index = None
        values, read_error = get_sheet_values(service, stored["sheet_id"], quote_tab(stored["tab"]))
        if read_error:
            logging.warning(f"board: resume run {run_id}: cannot read the board, continuing without "
                            f"board updates: {read_error}")
        else:
            headers = values[0] if values else []
            expert_column = board.header_index(headers, board.EXPERT_HEADER)
            file_column = board.header_index(headers, board.FILE_HEADER)
            if expert_column is None or file_column is None:
                logging.warning(f"board: resume run {run_id}: the board has no EXPERT or FILE column, "
                                "continuing without board updates")
            else:
                links, link_error = get_sheet_links(service, stored["sheet_id"], quote_tab(stored["tab"]))
                if link_error:
                    logging.warning(f"board: resume run {run_id}: cannot read the board links, "
                                    f"continuing without board updates: {link_error}")
                else:
                    row_index, reason = board.find_run_row(values, links, stored["row_index"],
                                                           stored["expert_label"], run["sheet_id"],
                                                           expert_column, file_column)
                    if row_index is None:
                        logging.warning(f"board: resume run {run_id}: {reason}, continuing without "
                                        "board updates")
                    else:
                        columns = board_columns(headers)

        file_row = {"row_index": row_index if row_index is not None else stored["row_index"],
                    "label": stored["expert_label"], "file_link": "", "status": "",
                    "prompt_key": run["expert"], "skip_reason": None}

        if finished:
            summary = {"stopped_early": False, "jobs_left": 0, "processed": 0}
            saved = finish_file(pool, service, run_id, run["sheet_id"], file_row, columns,
                                write_cell, output_dir, summary, lock_connection=lock_connection)
            return (saved, None)

        requeued, error = requeue_working(pool, run_id)
        if error:
            return (None, error)

        progress, error = run_progress(pool, run_id)
        if error:
            return (None, error)
        done = progress["done"]
        total = progress["queued"] + progress["working"] + progress["done"]
        lookup_state = "on"
        if not details["lookup_enabled"]:
            lookup_state = "off"
        logging.info(f"run {run_id}: {requeued} working jobs back in the queue, expert {run['expert']}, "
                     f"email lookup {lookup_state}")

        writer = ProgressWriter(write_cell, try_write_cell)
        if row_index is not None:
            write_cell(row_index, columns["status"], BOARD_STATUS_RUNNING)
            writer.start(row_index, columns["progress"], board.progress_running(run_id, done, total))

        def on_progress(done_now: int, total_now: int) -> None:
            writer.live(row_index, columns["progress"],
                        board.progress_running(run_id, done_now, total_now))

        summary, error = run_workers(
            pool, mistral_client, openrouter_client, prompts, run["expert"], run_id, workers,
            details["lookup_enabled"], details["prompt_change"] == "redo", max_cost,
            on_progress=on_progress, lock_connection=lock_connection,
        )
        if error:
            return (fail_file(file_row, columns, write_cell, error, run_id, 0, 0.0), None)

        return (finish_file(pool, service, run_id, run["sheet_id"], file_row, columns, write_cell,
                            output_dir, summary, lock_connection=lock_connection), None)
    finally:
        if owns_lock:
            release_run_lock(lock_connection)


def dry_run_board(pool: ConnectionPool, file_services: list[Resource], runnable: list[dict],
                  skipped: list[dict], lookup_enabled: bool,
                  prompt_change: str, not_chosen: int = 0) -> tuple[dict | None, str | None]:
    """Read every runnable file, log what it would cost, and write nothing anywhere."""

    total_rows = 0
    total_cached = 0
    total_new = 0
    total_prompt_changed = 0
    total_no_pdf = 0
    total_cost = 0.0
    errors = 0
    with_results = 0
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
        if plan["result_tabs"]:
            with_results += 1
            names = ", ".join(repr(title) for title in plan["result_tabs"])
            logging.warning(f"row {file_row['row_index']}: already holds results in tab {names}")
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
        "not_chosen": not_chosen,
        "with_results": with_results,
        "errors": errors,
        "estimated_cost_usd": round(total_cost, 4),
    }
    logging.info(f"board: {len(runnable)} files, {total_rows} rows, {total_cached} cached, "
                 f"{total_new} new, {total_prompt_changed} prompt changed, "
                 f"{total_no_pdf} no pdf, {not_chosen} rows not chosen, "
                 f"{with_results} files already hold results, about ${total_cost:.2f}")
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
              lookup_enabled: bool, prompt_change: str,
              rows_wanted: list[int] | None = None) -> tuple[dict | None, str | None]:
    """Read the week tab, run the waiting files, and leave the board up to date.

    rows_wanted restricts the run to those board rows; None runs every runnable row. A wanted
    row that cannot run stops the whole board before anything is written or paid for.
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

    runnable, error = board.choose_rows(rows, rows_wanted)
    if error:
        return (None, error)

    skipped = []
    not_chosen = []
    if rows_wanted is None:
        for row in rows:
            if row["skip_reason"]:
                skipped.append(row)
                logging.info(f"skip row {row['row_index']}: {row['skip_reason']}")
    else:
        chosen_indexes = set()
        for row in runnable:
            chosen_indexes.add(row["row_index"])
        for row in rows:
            if row["row_index"] not in chosen_indexes:
                not_chosen.append(row)
    logging.info(f"board {sheet_id}, tab {tab!r}: {len(runnable)} files to run, "
                 f"{len(skipped)} rows skipped, {len(not_chosen)} rows not chosen")

    _, month_error = check_month(pool, expire_holds=not dry_run)
    if month_error:
        logging.warning(f"{month_error}; each file is checked again before it starts")

    if dry_run:
        return dry_run_board(pool, file_services, runnable, skipped, lookup_enabled, prompt_change,
                             len(not_chosen))

    lock = threading.Lock()

    def write_cell(row_index: int, column_index: int | None, value: str) -> None:
        if column_index is None:
            return
        with lock:
            _, error = update_cell(board_service, sheet_id, tab, row_index, column_index, value)
        if error:
            logging.error(f"board: row {row_index}: {error}")

    def try_write_cell(row_index: int, column_index: int | None, value: str) -> bool:
        """A live Progress write that never waits: skipped when the board is being written."""

        if column_index is None:
            return True
        if not lock.acquire(blocking=False):
            return False
        try:
            _, error = update_cell(board_service, sheet_id, tab, row_index, column_index, value)
        finally:
            lock.release()
        if error:
            logging.error(f"board: row {row_index}: {error}")
        return True

    headers = board.header_with_board_columns(values[0])
    if headers != values[0]:
        _, error = update_row(board_service, sheet_id, tab, 1, headers)
        if error:
            return (None, f"board: write header: {error}")
    columns = board_columns(headers)

    gate = CostGate(max_cost, MonthBudget(pool))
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
            board_row = {"sheet_id": sheet_id, "tab": tab, "row_index": file_row["row_index"],
                         "expert_label": file_row["label"]}
            result = run_file(pool, service, mistral_client, openrouter_client, file_row, columns,
                              write_cell, workers, lookup_enabled, prompt_change, max_cost, gate,
                              output_dir, board_row, try_write_cell)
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
        "not_chosen": len(not_chosen),
        "left_not_started": start["left"],
        "rows": counts["rows"],
        "cost_usd": round(cost, 4),
        "stopped_by": gate.stopped_by,
    }
    logging.info(f"board: {counts['done']} files done, {counts['errors']} errors, "
                 f"{counts['stopped']} stopped at a limit, "
                 f"{counts['prompt_changed']} left NOT STARTED by prompt, "
                 f"{len(skipped)} rows skipped, {len(not_chosen)} rows not chosen, "
                 f"{start['left']} files not started, "
                 f"{counts['rows']} rows, ${cost:.2f}")
    return (summary, None)
