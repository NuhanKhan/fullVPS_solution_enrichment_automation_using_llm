import json
import logging

import httplib2
from google.auth.exceptions import TransportError
from google.oauth2 import service_account
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError

from enrichment.config import (
    GOOGLE_SERVICE_ACCOUNT_JSON,
    SHEETS_BATCH_SIZE,
    SHEETS_MAX_CELLS_PER_WRITE,
)
from enrichment.sheets_retry import execute, is_broken_connection, is_server_error

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Google API errors plus network failures. Code bugs (KeyError, TypeError) still crash on purpose.
GOOGLE_ERRORS = (HttpError, TransportError, OSError, httplib2.ServerNotFoundError)

def get_service() -> Resource:
    credentials = service_account.Credentials.from_service_account_file(
    GOOGLE_SERVICE_ACCOUNT_JSON,
    scopes=SCOPES,
    )
    service = build("sheets", "v4", credentials=credentials)

    return service

def get_service_account_email() -> tuple[str | None, str | None]:
    """The address a sheet must be shared with so this app can open it."""

    try:
        with open(GOOGLE_SERVICE_ACCOUNT_JSON, encoding="utf-8") as f:
            return (json.load(f)["client_email"], None)
    except (OSError, ValueError, KeyError) as e:
        logging.error(f"Error reading client_email from {GOOGLE_SERVICE_ACCOUNT_JSON}: {e}")
        return (None, str(e))

def quote_tab(tab: str) -> str:
    """A1 notation for a whole tab. Quotes always, so names with spaces or digits work."""

    return "'" + tab.replace("'", "''") + "'"


def column_letter(index: int) -> str:
    """The A1 column name of a zero based column index: 0 -> A, 26 -> AA."""

    letters = ""
    number = index + 1
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def get_sheet_links(service: Resource, sheet_id: str, range_name: str) -> tuple[list[list] | None, str | None]:
    """The hyperlink of every cell in a range, aligned with the values grid.

    The values API returns only the text of a cell; a link such as "Open file" is kept as a
    hyperlink and needs includeGridData. A cell without a link comes back as "".
    """

    try:
        request = service.spreadsheets().get(
            spreadsheetId=sheet_id,
            ranges=[range_name],
            includeGridData=True,
            fields="sheets.data.rowData.values(hyperlink)",
        )
        grid = execute(request, repeat_safe=True)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error reading links in {range_name}: {e}")
        return (None, str(e))

    rows = []
    for sheet in grid.get("sheets", []):
        for data in sheet.get("data", []):
            for row_data in data.get("rowData", []):
                links = []
                for cell in row_data.get("values", []):
                    links.append(cell.get("hyperlink", ""))
                rows.append(links)
    return (rows, None)


def update_cell(service: Resource, sheet_id: str, tab: str, row_index: int, column_index: int,
                value: str) -> tuple[bool | None, str | None]:
    """Write one cell. Returns (True, None) or (None, error)."""

    range_name = f"{quote_tab(tab)}!{column_letter(column_index)}{row_index}"
    try:
        request = service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": [[value]]},
        )
        execute(request, repeat_safe=True)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error writing {range_name}: {e}")
        return (None, str(e))
    return (True, None)


def update_row(service: Resource, sheet_id: str, tab: str, row_index: int,
               values: list) -> tuple[bool | None, str | None]:
    """Write one row from column A. Returns (True, None) or (None, error)."""

    range_name = f"{quote_tab(tab)}!A{row_index}"
    try:
        request = service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": [values]},
        )
        execute(request, repeat_safe=True)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error writing row {row_index} of {tab}: {e}")
        return (None, str(e))
    return (True, None)


def get_tabs(service: Resource, sheet_id: str) -> tuple[list[dict] | None, str | None]:
    """List tabs in sheet order. Returns ([{"title", "sheetId"}, ...], None) or (None, error)."""

    try:
        request = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties(title,sheetId)")
        meta = execute(request, repeat_safe=True)
        tabs = []
        for sheet in meta.get("sheets", []):
            tabs.append({"title": sheet["properties"]["title"], "sheetId": sheet["properties"]["sheetId"]})
        return (tabs, None)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error opening sheet {sheet_id}: {e}")
        return (None, str(e))

def get_sheet_values(service: Resource, sheet_id: str, range_name: str) -> tuple[list[list] | None, str | None]:
    """Read a range. Returns (values, None) on success, (None, error message) on failure."""

    try:
        sheet = service.spreadsheets()
        request = sheet.values().get(spreadsheetId=sheet_id, range=range_name)
        result = execute(request, repeat_safe=True)
        values = result.get("values", [])

        return (values, None)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error reading {range_name}: {e}")
        return (None, str(e))

def ensure_tab(service: Resource, sheet_id: str, tab: str) -> tuple[bool | None, str | None]:
    """Create the tab if it does not exist. Returns (True if created, None) or (None, error)."""

    tabs, error = get_tabs(service, sheet_id)
    if error:
        return (None, error)
    for existing in tabs:
        if existing["title"] == tab:
            return (False, None)

    request = service.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
    )
    try:
        execute(request, repeat_safe=False)
        logging.info(f"Created tab {tab}")
        return (True, None)
    except GOOGLE_ERRORS as e:
        if not is_broken_connection(e) and not is_server_error(e):
            logging.error(f"Error creating tab {tab}: {e}")
            return (None, str(e))

    # addSheet is not repeated blindly: the failed call may still have made the tab.
    tabs, error = get_tabs(service, sheet_id)
    if error:
        return (None, error)
    for existing in tabs:
        if existing["title"] == tab:
            logging.info(f"Created tab {tab}")
            return (True, None)

    try:
        execute(request, repeat_safe=False)
        logging.info(f"Created tab {tab}")
        return (True, None)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error creating tab {tab}: {e}")
        return (None, str(e))

def rows_to_dicts(values: list[list]) -> tuple[list[dict] | None, str | None]:
    """Turn sheet values into row dicts. Returns (None, error) if the tab has no header row."""

    if not values or not values[0]:
        return (None, "no header row")

    column_headers = values[0]
    formatted_values = []

    for row_index, row in enumerate(values[1:]):
        temp_dict = {}
        temp_dict["row_index"] = row_index + 2  # +2 to account for the header row and 0-based indexing
        for i in range(len(column_headers)):
            if i < len(row):
                temp_dict[column_headers[i]] = row[i]
            else:
                temp_dict[column_headers[i]] = ""
        formatted_values.append(temp_dict)

    return (formatted_values, None)


def dicts_to_rows(dicts: list[dict], header_row: list[str]) -> list[list]:
    if not dicts:
        return []
    rows = []
    #no need of header row as we will be using a different function to get the header row

    for d in dicts:
        row = [d.get(key, "") for key in header_row]
        rows.append(row)

    return rows


def merge_header(existing_header: list[str], new_header: list[str]) -> list[str]:
    merged_header = existing_header.copy()
    for column in new_header:
        if column not in merged_header:
            merged_header.append(column)
    return merged_header

def chunk_rows(rows: list[list], size: int) -> list[list[list]]:
    """Split rows into batches of at most size rows."""

    batches = []
    for start in range(0, len(rows), size):
        batches.append(rows[start:start + size])
    return batches

def leftover_ranges(tab: str, new_rows: int, new_width: int, old_rows: int, old_width: int) -> list[str]:
    """The A1 ranges of an old table that a smaller new table written at A1 does not cover.

    Rows and widths count sheet rows and columns, header included. Returns the rows below the new
    table and the columns to its right, each only where the old table reached.
    """

    ranges = []
    if old_width < 1:
        return ranges
    if old_rows > new_rows:
        ranges.append(f"{quote_tab(tab)}!A{new_rows + 1}:{column_letter(old_width - 1)}{old_rows}")
    if old_width > new_width:
        last_row = min(new_rows, old_rows)
        ranges.append(f"{quote_tab(tab)}!{column_letter(new_width)}1:{column_letter(old_width - 1)}{last_row}")
    return ranges


def clear_range(service: Resource, sheet_id: str, range_name: str) -> tuple[bool | None, str | None]:
    """Blank the values in one A1 range. Clearing twice gives the same result, so it may be repeated."""

    try:
        request = service.spreadsheets().values().clear(spreadsheetId=sheet_id, range=range_name, body={})
        execute(request, repeat_safe=True)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error clearing {range_name}: {e}")
        return (None, f"clear {range_name}: {e}")
    return (True, None)


def grow_tab(service: Resource, sheet_id: str, tab: str, rows_needed: int) -> tuple[bool | None, str | None]:
    """Give a tab at least rows_needed rows. Never makes it smaller. Returns (True if changed, None) or (None, error)."""

    try:
        request = service.spreadsheets().get(
            spreadsheetId=sheet_id, fields="sheets.properties(title,sheetId,gridProperties.rowCount)",
        )
        meta = execute(request, repeat_safe=True)
        for sheet in meta.get("sheets", []):
            properties = sheet["properties"]
            if properties["title"] != tab:
                continue
            if properties.get("gridProperties", {}).get("rowCount", 0) >= rows_needed:
                return (False, None)
            change = {
                "properties": {"sheetId": properties["sheetId"], "gridProperties": {"rowCount": rows_needed}},
                "fields": "gridProperties.rowCount",
            }
            request = service.spreadsheets().batchUpdate(
                spreadsheetId=sheet_id, body={"requests": [{"updateSheetProperties": change}]},
            )
            execute(request, repeat_safe=True)
            return (True, None)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error growing tab {tab} to {rows_needed} rows: {e}")
        return (None, str(e))

    return (None, f"tab {tab!r} not found")


def write_table(service: Resource, sheet_id: str, tab: str, header: list[str],
                rows: list[list]) -> tuple[int | None, str | None]:
    """Write header and rows to a tab in as few update calls as possible.

    Returns (cells written, None) or (None, error).
    """

    if not header:
        return (0, None)

    _created, error = ensure_tab(service, sheet_id, tab)
    if error:
        return (None, f"export: {error}")

    # The header takes one row of the first part, so leave room for it there
    rows_per_part = max(1, SHEETS_MAX_CELLS_PER_WRITE // len(header))
    first_part_rows = max(1, rows_per_part - 1)

    # A write grows the tab only when it starts inside it, so a later part would be refused
    if len(rows) > first_part_rows:
        _grown, error = grow_tab(service, sheet_id, tab, len(rows) + 1)
        if error:
            return (None, f"export: {error}")

    written_cells = 0
    start_row = 1
    offset = 0

    while True:
        if start_row == 1:
            take = first_part_rows
            part_values = [header]
        else:
            take = rows_per_part
            part_values = []
        part_rows = rows[offset:offset + take]
        part_values.extend(part_rows)

        try:
            request = service.spreadsheets().values().update(
                spreadsheetId=sheet_id,
                range=f"{quote_tab(tab)}!A{start_row}",
                valueInputOption="RAW",
                body={"values": part_values},
            )
            execute(request, repeat_safe=True)
        except GOOGLE_ERRORS as e:
            logging.error(f"Error writing table to {tab} from row {start_row}: {e}")
            return (None, f"export: {e}")

        written_cells += len(part_values) * len(header)
        start_row += len(part_values)
        offset += len(part_rows)

        if offset >= len(rows):
            break

    return (written_cells, None)

def write_rows(service: Resource, sheet_id: str, tab: str, dicts: list[dict]) -> tuple[int | None, str | None]:
    """Append dicts to a tab, adding new headers at the end. Returns (rows written, None) or (None, error)."""

    if not dicts:
        return (0, None)

    # Only row 1 is needed for the header
    existing_values, error = get_sheet_values(service, sheet_id, f"{quote_tab(tab)}!1:1")
    if error:
        return (None, f"read header: {error}")
    existing_header = existing_values[0] if existing_values else []

    # Merge the existing header with the new header from the dicts
    new_header = []
    for d in dicts:
        for key in d:
            new_header.append(key)
    merged_header = merge_header(existing_header, new_header)

    # New columns on an existing header usually mean LLM key drift, so make them visible
    if existing_header:
        for column in merged_header[len(existing_header):]:
            logging.warning(f"New column added to {tab}: {column}")

    # Convert dicts to rows based on the merged header
    rows = dicts_to_rows(dicts, merged_header)

    try:
        # 1. Header goes to row 1
        request = service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"{quote_tab(tab)}!1:1",
            valueInputOption="RAW",
            body={"values": [merged_header]},
        )
        execute(request, repeat_safe=True)
    except GOOGLE_ERRORS as e:
        logging.error(f"Error writing header to {tab}: {e}")
        return (None, f"write header: {e}")

    # 2. Data rows go below, in batches
    written = 0
    for batch in chunk_rows(rows, SHEETS_BATCH_SIZE):
        try:
            request = service.spreadsheets().values().append(
                spreadsheetId=sheet_id,
                range=f"{quote_tab(tab)}!A1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": batch},
            )
            # An append is never repeated: the first one may have landed before the error.
            execute(request, repeat_safe=False)
        except GOOGLE_ERRORS as e:
            logging.error(f"Error appending rows to {tab} after {written} rows: {e}")
            return (None, f"append: {written} of {len(rows)} rows written: {e}")
        written += len(batch)

    return (written, None)
