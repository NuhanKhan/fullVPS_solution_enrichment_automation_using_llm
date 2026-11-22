import csv
import io
import logging
import os

from enrichment.format_output import format_value
from enrichment.sheets import merge_header


def build_table(output_rows: list[dict]) -> tuple[list[str], list[list]]:
    """Turn output row dicts into one table: a header in first seen order and formatted rows."""

    header = []
    for output_row in output_rows:
        header = merge_header(header, list(output_row))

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
