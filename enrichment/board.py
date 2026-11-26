"""Pure job board logic: parse a week tab, choose the runnable files, format the cell text.

The week tab has a header row EXPERT | FILE | STATUS | Deadline and one row per file.
The FILE cell is the text "Open file" with the link to that expert's input sheet kept as a
cell hyperlink. This module never talks to Sheets; board_runner.py does that.
"""

import csv
import io

from enrichment.config import (
    BOARD_OUTPUT_TAB,
    BOARD_STATUS_WAITING,
    OUTPUT_TAB_PATTERN,
)
from enrichment.sheet_link import parse_sheet_link

EXPERT_HEADER = "EXPERT"
FILE_HEADER = "FILE"
STATUS_HEADER = "STATUS"
PROGRESS_HEADER = "Progress"
OUTPUT_HEADER = "Output"

OUTPUT_LINK = "https://docs.google.com/spreadsheets/d/{sheet_id}/edit#gid={gid}"


def header_index(headers: list[str], name: str) -> int | None:
    """The column of a header, compared trimmed and case-insensitively."""

    wanted = name.strip().lower()
    for index, header in enumerate(headers):
        if str(header).strip().lower() == wanted:
            return index
    return None


def cell(row: list, index: int) -> str:
    if index < len(row):
        return str(row[index])
    return ""


def link_cell(links: list[list], row_position: int, column: int) -> str:
    """The hyperlink of one cell of the grid, or "" when the cell has none."""

    if row_position >= len(links):
        return ""
    row = links[row_position]
    if column >= len(row):
        return ""
    return row[column]


def board_settings(settings: dict | None) -> dict | None:
    """The board row a run came from, or None for a run started from a sheet link."""

    if not settings:
        return None
    return settings.get("board")


def file_link_sheet_id(link: str) -> str | None:
    """The spreadsheet id of a FILE cell link, or None when it is not a spreadsheet link."""

    parsed, error = parse_sheet_link(link)
    if error:
        return None
    return parsed["sheet_id"]


def row_is_run(values: list[list], links: list[list], position: int, label: str, sheet_id: str,
               expert_column: int, file_column: int) -> bool:
    """True when this row still holds the run's EXPERT label and points at the run's file sheet."""

    if position >= len(values):
        return False
    if cell(values[position], expert_column).strip() != label:
        return False
    link = link_cell(links, position, file_column).strip()
    return file_link_sheet_id(link) == sheet_id


def find_run_row(values: list[list], links: list[list], row_index: int, label: str, sheet_id: str,
                 expert_column: int, file_column: int) -> tuple[int | None, str | None]:
    """The board row of a resumed run: the stored one when it still matches, else the single match.

    Returns (row_index, None) or (None, reason). A reason that says how many rows matched lets the
    caller warn and continue the run without board updates.
    """

    if row_is_run(values, links, row_index - 1, label, sheet_id, expert_column, file_column):
        return (row_index, None)

    matches = []
    for position in range(1, len(values)):
        if row_is_run(values, links, position, label, sheet_id, expert_column, file_column):
            matches.append(position + 1)

    if len(matches) == 1:
        return (matches[0], None)
    if not matches:
        return (None, f"no board row holds {label!r} and the file link any more")
    return (None, f"{len(matches)} board rows hold {label!r} and the file link")


def parse_board(values: list[list], links: list[list], expert_map: dict[str, str],
                prompt_keys: set[str]) -> tuple[list[dict] | None, str | None]:
    """One dict per data row of the week tab, in board order.

    A row is runnable when its status is NOT STARTED, its FILE cell has a spreadsheet link,
    and its EXPERT label is in the map and points to an existing prompt file. Every other
    row gets a skip_reason instead of a prompt_key.
    """

    if not values or not values[0]:
        return (None, "week tab has no header row")

    headers = values[0]
    expert_column = header_index(headers, EXPERT_HEADER)
    file_column = header_index(headers, FILE_HEADER)
    status_column = header_index(headers, STATUS_HEADER)
    for name, column in ((EXPERT_HEADER, expert_column), (FILE_HEADER, file_column),
                         (STATUS_HEADER, status_column)):
        if column is None:
            return (None, f"week tab has no {name!r} column")

    rows = []
    for position in range(1, len(values)):
        values_row = values[position]
        label = cell(values_row, expert_column).strip()
        status = cell(values_row, status_column).strip()
        file_link = link_cell(links, position, file_column).strip()
        prompt_key = None
        skip_reason = None

        if status.upper() != BOARD_STATUS_WAITING:
            if status:
                skip_reason = f"status is {status!r}"
            else:
                skip_reason = "status is blank"
        elif not file_link:
            skip_reason = "no file link"
        else:
            _parsed, error = parse_sheet_link(file_link)
            if error:
                skip_reason = "file link is not a spreadsheet link"
            elif label not in expert_map:
                skip_reason = f"no prompt for {label!r}"
            else:
                key = expert_map[label]
                if key not in prompt_keys:
                    skip_reason = f"no prompt file for {key!r}"
                else:
                    prompt_key = key

        rows.append({
            "row_index": position + 1,
            "label": label,
            "file_link": file_link,
            "status": status,
            "prompt_key": prompt_key,
            "skip_reason": skip_reason,
        })
    return (rows, None)


def parse_rows(text: str) -> tuple[list[int] | None, str | None]:
    """The row numbers of a --rows request: numbers and inclusive ranges, sorted, no duplicates."""

    if not text or not text.strip():
        return (None, "board: --rows is empty")

    numbers = set()
    for part in text.split(","):
        token = part.strip()
        if "-" in token:
            pieces = token.split("-")
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                return (None, f"board: --rows: {token!r} is not a number")
            start = int(pieces[0])
            end = int(pieces[1])
            if start < 2:
                return (None, f"board: --rows: {token!r} is below row 2 (the header is row 1)")
            if end < start:
                return (None, f"board: --rows: range {token!r} runs backwards")
            for number in range(start, end + 1):
                numbers.add(number)
        else:
            if not token.isdigit():
                return (None, f"board: --rows: {token!r} is not a number")
            number = int(token)
            if number < 2:
                return (None, f"board: --rows: {token!r} is below row 2 (the header is row 1)")
            numbers.add(number)
    return (sorted(numbers), None)


def choose_rows(rows: list[dict], wanted: list[int] | None) -> tuple[list[dict] | None, str | None]:
    """The rows a run may touch: every runnable row, or exactly the wanted ones.

    A wanted row that cannot run is an error that names every such row, so a request for rows
    never leaves one out silently.
    """

    if wanted is None:
        chosen = []
        for row in rows:
            if not row["skip_reason"]:
                chosen.append(row)
        return (chosen, None)

    by_index = {}
    for row in rows:
        by_index[row["row_index"]] = row

    chosen = []
    problems = []
    for row_index in wanted:
        row = by_index.get(row_index)
        if row is None:
            problems.append(f"row {row_index}: not on the board")
        elif row["skip_reason"]:
            problems.append(f"row {row_index}: {row['skip_reason']}")
        else:
            chosen.append(row)

    if problems:
        return (None, "board: --rows: " + "; ".join(problems))
    chosen.sort(key=lambda row: row["row_index"])
    return (chosen, None)


def is_result_header(header: list) -> bool:
    """True when a tab's header is another system's result output: pdf_url and expert_fit."""

    names = []
    for value in header:
        names.append(str(value).replace("\ufeff", "").strip())
    return "pdf_url" in names and "expert_fit" in names


def parse_expert_map(text: str) -> tuple[dict[str, str] | None, str | None]:
    """Read prompts/expert_map.csv: columns board_label,prompt_key, one label per line."""

    lines = csv.reader(io.StringIO(text))
    header = None
    expert_map = {}
    for row in lines:
        if not row or not any(part.strip() for part in row):
            continue
        if header is None:
            header = [part.strip() for part in row]
            if "board_label" not in header:
                return (None, "expert map has no 'board_label' column")
            if "prompt_key" not in header:
                return (None, "expert map has no 'prompt_key' column")
            label_column = header.index("board_label")
            key_column = header.index("prompt_key")
            continue
        label = cell(row, label_column).strip()
        prompt_key = cell(row, key_column).strip()
        if label and prompt_key:
            expert_map[label] = prompt_key

    if header is None:
        return (None, "expert map is empty")
    return (expert_map, None)


def header_with_board_columns(headers: list[str]) -> list[str]:
    """The header row with Progress and Output at the end, added only when missing."""

    result = list(headers)
    for name in (PROGRESS_HEADER, OUTPUT_HEADER):
        if header_index(result, name) is None:
            result.append(name)
    return result


def tab_has_content(values: list[list]) -> bool:
    """True when any cell of a tab holds text, used to never overwrite an earlier Output."""

    for row in values:
        for value in row:
            if str(value).strip():
                return True
    return False


def output_tab_name(titles: list[str], output_nonempty: bool, run_id: int) -> str:
    """Where to export: Output, unless an earlier run already filled it."""

    if BOARD_OUTPUT_TAB in titles and output_nonempty:
        return OUTPUT_TAB_PATTERN.format(run_id=run_id)
    return BOARD_OUTPUT_TAB


def output_link(sheet_id: str, gid: int) -> str:
    return OUTPUT_LINK.format(sheet_id=sheet_id, gid=gid)


def progress_starting() -> str:
    return "starting"


def progress_running(run_id: int, done: int, rows: int) -> str:
    return f"run {run_id}: {done}/{rows}"


def progress_done(run_id: int, rows: int, cost: float) -> str:
    return f"run {run_id}: {rows} rows, ${cost:.2f}"


def progress_stopped(run_id: int, done: int, rows: int, limit: str = "cost limit") -> str:
    return f"stopped at {limit}, run {run_id}: {done}/{rows}, resume with --resume {run_id}"


def progress_error(message: str, run_id: int | None) -> str:
    """The Progress cell of a file that stopped, with how to pick up its rows again."""

    if run_id is None:
        return message
    return f"{message}; resume with --resume {run_id} or --export {run_id}"


def progress_prompt_changed(rows: int) -> str:
    return (f"{rows} rows were scored with an older prompt; run the board with --redo-changed (paid) "
            "or --keep-old (free)")


def format_plan(file_row: dict, counts: dict, estimate: float) -> str:
    """One line of the --dry-run plan for a file."""

    rows = 0
    for count in counts.values():
        rows += count
    return (f"row {file_row['row_index']}: {file_row['label']} -> {file_row['prompt_key']}, "
            f"{rows} rows, {counts['cached']} cached, {counts['prompt changed']} prompt changed, "
            f"{counts['new']} new, about ${estimate:.2f}")
