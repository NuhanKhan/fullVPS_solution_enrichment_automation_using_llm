import csv
import io
import logging
import os

from googleapiclient.discovery import Resource
from psycopg_pool import ConnectionPool

from enrichment.config import COMPLAINT_LINK_COLUMN, OUTPUT_TAB_PATTERN
from enrichment.format_output import build_output_rows, default_columns, format_value
from enrichment.job_queue import get_run, run_jobs
from enrichment.sheets import write_table


def build_table(output_rows: list[dict]) -> tuple[list[str], list[list]]:
    """Turn output row dicts into one table: default columns first, then any extra by name.

    Every row has all default columns even when only a failed row is present, so every run's tab
    starts with the same columns in the same order. jsonb does not keep key order, which is why the
    order comes from format_output.default_columns, not from the row dicts.
    """

    if not output_rows:
        return ([], [])

    header = default_columns()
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
    left out, because it was never processed.
    """

    output_rows = []
    for job in jobs:
        if job["output_rows"] is not None:
            output_rows.extend(job["output_rows"])
        elif job["error"]:
            pdf_result = {"text": "", "source": "", "error": None}
            output_rows.extend(build_output_rows(
                expert, job["input_row"], COMPLAINT_LINK_COLUMN, pdf_result, None, job["error"],
            ))
    return output_rows


def export_run(service: Resource, pool: ConnectionPool, run_id: int,
               output_dir: str) -> tuple[dict | None, str | None]:
    """Write a run's output to a CSV and to its tab in the input sheet.

    The CSV is saved before the sheet is written, so a sheet failure still leaves the CSV. A run
    without an output_tab uses OUTPUT_TAB_PATTERN. Returns
    ({"rows", "csv_path", "tab", "cells"}, None) or (None, error).
    """

    run, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if run is None:
        return (None, f"export: run {run_id} not found")

    jobs, error = run_jobs(pool, run_id)
    if error:
        return (None, error)

    header, rows = build_table(output_rows_from_jobs(run["expert"], jobs))
    csv_path = os.path.join(output_dir, f"run_{run_id}.csv")
    saved_path, error = save_csv(csv_path, table_to_csv(header, rows))
    if error:
        return (None, error)

    tab = run["output_tab"]
    if tab is None:
        tab = OUTPUT_TAB_PATTERN.format(run_id=run_id)

    cells, error = write_table(service, run["sheet_id"], tab, header, rows)
    if error:
        return (None, error)

    return ({"rows": len(rows), "csv_path": saved_path, "tab": tab, "cells": cells}, None)
