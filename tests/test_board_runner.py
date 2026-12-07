import json
import os
import re
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from googleapiclient.errors import HttpError
from psycopg_pool import ConnectionPool

from enrichment.board_runner import (
    ProgressWriter,
    prompt_keys,
    read_expert_map,
    resume_board_run,
    run_board,
)
from enrichment.db import apply_schema
from enrichment.pipeline import run_pipeline
from enrichment.store import save_extract

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

TEST_DB_POOL_SIZE = 4
COST_PER_CALL = 0.01
NATIVE_TEXT_COST = 0.0
COST_PER_ROW = 0.015

DROP_TABLES = "DROP TABLE IF EXISTS spending_reservations, spending_limits, job_steps, jobs, runs, ocr_texts, extracts CASCADE"

BOARD_SHEET = "board-sheet"
BOARD_TAB = "Week"
BOARD_GID = 100
HEADERS = ["EXPERT", "FILE", "STATUS", "Deadline"]

LABEL = "Dr. Kathryn Maxwell - Family Medicine Telemedicine Urgent Care"
EXPERT = "expert-a"

EXTRACT_REPLY = {
    "attorneys": [
        {"first_name": "Ann", "last_name": "Lee", "email": "ann@example.com", "phone": "", "address": ""},
    ],
    "case_name_short": "A v B",
    "summary": "A short summary.",
    "expert_fit": "not_fit",
    "outreach_one_liner": "A useful opening line.",
}

PROMPTS = {
    "expert": "{{pdf_text}} opener {{opener_number}}",
    "expert_version": "v1",
    "lookup_system": "look up the email",
    "lookup_user": "{{first_name}} {{last_name}} {{firm}} {{address}} {{phone}}",
    "lookup_rule": {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]},
    "fit_field": "expert_fit",
    "oneliner_rules": {
        "openers": ["I came across", "I stumbled upon"],
        "tail": "and wanted to connect about expert review.",
        "generic_issue": "the issues alleged",
        "generic_suits": ["other", "non_relevant_case"],
    },
}

STATUS_COLUMN = 2
PROGRESS_COLUMN = 4
OUTPUT_COLUMN = 5

CELL = re.compile(r"^([A-Z]+)(\d+)$")


class FakeResponse:
    status = 500
    reason = "Server Error"


def http_error() -> HttpError:
    return HttpError(FakeResponse(), b'{"error": {"message": "boom"}}')


class FakeRequest:

    def __init__(self, result: dict | None = None, on_execute=None):
        self.result = result or {}
        self.on_execute = on_execute

    def execute(self) -> dict:
        if self.on_execute is not None:
            self.on_execute()
        return self.result


def column_index(letters: str) -> int:
    index = 0
    for letter in letters:
        index = index * 26 + (ord(letter) - 64)
    return index - 1


def parse_range(range_name: str) -> tuple[str, str | None]:
    if "!" in range_name:
        title_part, cell = range_name.split("!", 1)
    else:
        title_part, cell = range_name, None
    return title_part.strip("'").replace("''", "'"), cell


def parse_start(cell: str | None) -> tuple[int, int]:
    if cell is None or cell == "":
        return (0, 0)
    match = CELL.match(cell)
    if not match:
        return (0, 0)
    return (int(match.group(2)) - 1, column_index(match.group(1)))


class FakeService:
    """A Google Sheets service over plain dicts, shared by the tests.

    sheets is {spreadsheet id: {tab title: rows}}. A cell value is a str. links is
    {(spreadsheet id, tab title, zero based row, zero based column): url}.
    """

    def __init__(self, sheets: dict[str, dict[str, list[list]]] | None = None,
                 links: dict[tuple[str, str, int, int], str] | None = None,
                 unreadable: set[tuple[str, str]] | None = None):
        self.sheets = sheets if sheets is not None else {}
        self.links = links if links is not None else {}
        self.unreadable = unreadable if unreadable is not None else set()
        self.gids = {}
        self.next_gid = 200
        self.writes = []
        self.reads = []
        self.threads = set()
        self.on_write = None
        self.on_request = None
        self.on_execute = None
        for sheet_id, tabs in self.sheets.items():
            for title in tabs:
                self.add_gid(sheet_id, title)

    def check_request(self, kind: str, range_name: str, values: list | None = None) -> None:
        if self.on_request is not None:
            self.on_request(kind, range_name, values)

    def check_execute(self, range_name: str, values: list | None = None) -> None:
        if self.on_execute is not None:
            self.on_execute(range_name, values)

    def add_gid(self, sheet_id: str, title: str) -> int:
        gid = self.next_gid
        self.next_gid += 1
        self.gids[(sheet_id, title)] = gid
        return gid

    def tab(self, sheet_id: str, title: str):
        return self.sheets.get(sheet_id, {}).get(title)

    def spreadsheets(self) -> "FakeSpreadsheets":
        return FakeSpreadsheets(self)


class FakeSpreadsheets:

    def __init__(self, service: FakeService):
        self.service = service

    def values(self) -> "FakeValues":
        return FakeValues(self.service)

    def get(self, spreadsheetId: str, fields: str, ranges: list[str] | None = None,
            includeGridData: bool | None = None) -> FakeRequest:
        self.service.threads.add(threading.get_ident())
        self.service.check_request("get", ranges[0] if ranges else "")
        tabs = self.service.sheets.get(spreadsheetId)
        if tabs is None:
            raise http_error()
        if "rowData" in fields:
            title, _cell = parse_range(ranges[0])
            rows = tabs.get(title)
            if rows is None:
                raise http_error()
            row_data = []
            for row_number, row in enumerate(rows):
                cells = []
                for column, value in enumerate(row):
                    cell = {"formattedValue": value}
                    link = self.service.links.get((spreadsheetId, title, row_number, column))
                    if link:
                        cell["hyperlink"] = link
                    cells.append(cell)
                row_data.append({"values": cells})
            return FakeRequest({"sheets": [{"data": [{"rowData": row_data}]}]})
        sheets = []
        for title in tabs:
            gid = self.service.gids[(spreadsheetId, title)]
            sheets.append({"properties": {"title": title, "sheetId": gid}})
        return FakeRequest({"sheets": sheets})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> FakeRequest:
        self.service.threads.add(threading.get_ident())
        title = body["requests"][0]["addSheet"]["properties"]["title"]
        self.service.check_request("batchUpdate", title)
        self.service.sheets[spreadsheetId][title] = []
        self.service.add_gid(spreadsheetId, title)
        return FakeRequest()


class FakeValues:

    def __init__(self, service: FakeService):
        self.service = service

    def get(self, spreadsheetId: str, range: str) -> FakeRequest:
        self.service.threads.add(threading.get_ident())
        self.service.check_request("read", range)
        title, _cell = parse_range(range)
        rows = self.service.tab(spreadsheetId, title)
        if rows is None:
            raise http_error()
        if (spreadsheetId, title) in self.service.unreadable:
            raise http_error()
        self.service.reads.append({"range": range, "values": [list(row) for row in rows]})
        return FakeRequest({"values": [list(row) for row in rows]})

    def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict) -> FakeRequest:
        self.service.threads.add(threading.get_ident())
        self.service.check_request("update", range, body["values"])
        title, cell = parse_range(range)
        rows = self.service.tab(spreadsheetId, title)
        if rows is None:
            raise http_error()
        start_row, start_column = parse_start(cell)
        values = body["values"]
        for row_offset, row_values in enumerate(values):
            row_number = start_row + row_offset
            while len(rows) <= row_number:
                rows.append([])
            row = rows[row_number]
            while len(row) < start_column + len(row_values):
                row.append("")
            for column_offset, value in enumerate(row_values):
                row[start_column + column_offset] = value
        write = {"range": range, "values": values}
        self.service.writes.append(write)
        if self.service.on_write is not None:
            self.service.on_write(write)
        return FakeRequest(on_execute=lambda: self.service.check_execute(range, values))


    def clear(self, spreadsheetId: str, range: str, body: dict) -> FakeRequest:
        self.service.threads.add(threading.get_ident())
        self.service.check_request("clear", range)
        title, cells = parse_range(range)
        rows = self.service.tab(spreadsheetId, title)
        if rows is None:
            raise http_error()
        start, end = cells.split(":")
        first_row, first_column = parse_start(start)
        last_row, last_column = parse_start(end)
        # The parameter is called range, like Google's, so the builtin is not used here
        row_number = first_row
        while row_number <= min(last_row, len(rows) - 1):
            row = rows[row_number]
            column = first_column
            while column <= min(last_column, len(row) - 1):
                row[column] = ""
                column += 1
            row_number += 1
        for row in rows:
            while row and row[-1] == "":
                row.pop()
        while rows and not rows[-1]:
            rows.pop()
        self.service.writes.append({"range": range, "values": "clear"})
        return FakeRequest()


class FakeUsage:

    def __init__(self, cost: float):
        self.cost = cost


class FakeMessage:

    def __init__(self, content: str):
        self.content = content


class FakeChoice:

    def __init__(self, content: str):
        self.message = FakeMessage(content)


class FakeCompletionResponse:

    def __init__(self, content: str, cost: float):
        self.choices = [FakeChoice(content)]
        self.usage = FakeUsage(cost)
        self.provider = "CoreWeave"


class FakeCompletions:

    def __init__(self, reply: dict, cost: float):
        self.reply = reply
        self.cost = cost
        self.calls = 0
        self.lock = threading.Lock()

    def create(self, **kwargs) -> FakeCompletionResponse:
        with self.lock:
            self.calls += 1
        return FakeCompletionResponse(json.dumps(self.reply), self.cost)


class FakeOpenRouter:

    def __init__(self, reply: dict = EXTRACT_REPLY, cost: float = COST_PER_CALL):
        self.chat = SimpleNamespace(completions=FakeCompletions(reply, cost))

    @property
    def calls(self) -> int:
        return self.chat.completions.calls


def native_text(client, url: str, steps=None, no_ocr: bool = False, month=None) -> dict:
    return {"text": f"complaint text {url}", "source": "native", "error": None, "cost": NATIVE_TEXT_COST}


def complaint_rows(count: int, name: str) -> list[list]:
    rows = [["Complaint Link", "Case"]]
    for offset in range(count):
        rows.append([f"https://example.com/{name}/{offset}.pdf", f"case {name} {offset}"])
    return rows


class TestBoardFiles(unittest.TestCase):

    def test_read_expert_map_reads_the_csv_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "expert_map.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"board_label,prompt_key\n{LABEL},{EXPERT}\n")

            expert_map, error = read_expert_map(path)

        self.assertIsNone(error)
        self.assertEqual(expert_map, {LABEL: EXPERT})

    def test_read_expert_map_of_a_missing_file_is_an_error(self):
        expert_map, error = read_expert_map("/does/not/exist/expert_map.csv")

        self.assertIsNone(expert_map)
        self.assertIn("expert map", error)

    def test_prompt_keys_lists_txt_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("one.txt", "two.txt", "notes.md"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write("prompt")

            keys, error = prompt_keys(tmp)

        self.assertIsNone(error)
        self.assertEqual(keys, {"one", "two"})

    def test_prompt_keys_of_a_missing_folder_is_an_error(self):
        keys, error = prompt_keys("/does/not/exist/prompts")

        self.assertIsNone(keys)
        self.assertIn("prompts", error)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not set")
class TestRunBoard(unittest.TestCase):

    def setUp(self):
        self.pool = ConnectionPool(TEST_DATABASE_URL, min_size=1, max_size=TEST_DB_POOL_SIZE, open=False)
        self.pool.open()
        self.pool.wait()
        with self.pool.connection() as conn:
            conn.execute(DROP_TABLES)
        applied, error = apply_schema(self.pool)
        self.assertIsNone(error)
        self.assertTrue(applied)
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

        patchers = [
            patch("enrichment.board_runner.read_expert_map", return_value=({LABEL: EXPERT}, None)),
            patch("enrichment.board_runner.prompt_keys", return_value=({EXPERT}, None)),
            patch("enrichment.board_runner.load_prompts", return_value=(PROMPTS, None)),
            patch("enrichment.pipeline.get_pdf_text", side_effect=native_text),
            patch("enrichment.pipeline.get_service_account_email",
                  return_value=("service@example.com", None)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.pool.close()

    def make_board(self, file_links: list[str], statuses: list[str] | None = None) -> FakeService:
        rows = [list(HEADERS)]
        links = {}
        for index, link in enumerate(file_links):
            row_number = index + 1
            status = "NOT STARTED"
            if statuses is not None:
                status = statuses[index]
            rows.append([LABEL, "Open file", status, "2026-11-20"])
            links[(BOARD_SHEET, BOARD_TAB, row_number, 1)] = link
        service = FakeService({BOARD_SHEET: {BOARD_TAB: rows}}, links)
        service.gids[(BOARD_SHEET, BOARD_TAB)] = BOARD_GID
        return service

    def file_link(self, sheet_id: str) -> str:
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"

    def make_file_service(self, sheet_id: str, rows: int = 2) -> FakeService:
        return FakeService({sheet_id: {"Final": complaint_rows(rows, sheet_id)}})

    def run_the_board(self, board_service: FakeService, file_services: list[FakeService],
            openrouter: FakeOpenRouter | None = None, workers: int = 1,
            max_cost: float | None = None, dry_run: bool = False,
            prompt_change: str = "stop",
            rows_wanted: list[int] | None = None) -> tuple[dict | None, str | None]:
        return run_board(
            self.pool, board_service, file_services, None, openrouter or FakeOpenRouter(),
            self.board_link(), self.tmp_dir.name, workers=workers, max_cost=max_cost,
            dry_run=dry_run, lookup_enabled=False, prompt_change=prompt_change,
            rows_wanted=rows_wanted,
        )

    def resume_the_board(self, service: FakeService, run_id: int,
            openrouter: FakeOpenRouter | None = None, workers: int = 1,
            max_cost: float | None = None) -> tuple[dict | None, str | None]:
        return resume_board_run(
            self.pool, service, None, openrouter or FakeOpenRouter(), run_id, None,
            workers, max_cost, self.tmp_dir.name,
        )

    def merge_services(self, *services: FakeService) -> FakeService:
        sheets = {}
        links = {}
        for service in services:
            for sheet_id, tabs in service.sheets.items():
                target = sheets.setdefault(sheet_id, {})
                for title, rows in tabs.items():
                    target[title] = [list(row) for row in rows]
            links.update(service.links)
        return FakeService(sheets, links)

    def stop_a_board_file(self, rows: int, max_cost: float) -> tuple[FakeService, FakeService, int]:
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=rows)
        summary, error = self.run_the_board(board_service, [file_service], workers=1, max_cost=max_cost)
        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        run_ids = self.run_ids()
        self.assertEqual(len(run_ids), 1)
        return board_service, file_service, run_ids[0]

    def run_ids(self) -> list[int]:
        with self.pool.connection() as conn:
            return [row[0] for row in conn.execute("SELECT id FROM runs ORDER BY id").fetchall()]

    def run_settings(self, run_id: int) -> dict:
        with self.pool.connection() as conn:
            return conn.execute("SELECT settings FROM runs WHERE id = %s", (run_id,)).fetchone()[0]

    def job_counts(self, run_id: int) -> dict:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT status, count(*) FROM jobs WHERE run_id = %s GROUP BY status", (run_id,),
            ).fetchall()
        return dict(rows)

    def run_status_of(self, run_id: int) -> str:
        with self.pool.connection() as conn:
            return conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,)).fetchone()[0]

    def seed_cached(self, url: str, prompt_version: str = "an-older-prompt",
                    fit: str | None = "not_fit") -> None:
        entry = {
            "url": url,
            "expert": EXPERT,
            "prompt_version": prompt_version,
            "source": "native",
            "cost": 0.0,
            "email_lookup": True,
            "extract": {"attorneys": [], "expert_fit": fit},
        }
        saved, error = save_extract(self.pool, entry)
        self.assertIsNone(error)
        self.assertTrue(saved)

    def board_link(self) -> str:
        return self.file_link(BOARD_SHEET)

    def board_cell(self, service: FakeService, row_number: int, column: int) -> str:
        rows = service.sheets[BOARD_SHEET][BOARD_TAB]
        if row_number - 1 >= len(rows):
            return ""
        row = rows[row_number - 1]
        if column >= len(row):
            return ""
        return row[column]

    def writes_to(self, service: FakeService, tab: str, cell: str) -> list:
        range_name = f"'{tab}'!{cell}"
        return [write["values"] for write in service.writes if write["range"] == range_name]

    def count_rows(self, table: str) -> int:
        with self.pool.connection() as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def run_statuses(self) -> list[str]:
        with self.pool.connection() as conn:
            return [row[0] for row in conn.execute("SELECT status FROM runs ORDER BY id").fetchall()]

    def test_three_files_run_and_each_row_goes_not_started_in_progress_done(self):
        links = [self.file_link(f"file-{number}") for number in range(3)]
        board_service = self.make_board(links)
        file_services = [self.make_file_service(f"file-{number}") for number in range(3)]

        summary, error = self.run_the_board(board_service, file_services)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 3)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["rows"], 6)
        self.assertAlmostEqual(summary["cost_usd"], 6 * COST_PER_CALL, places=4)
        self.assertEqual(self.count_rows("runs"), 3)
        self.assertEqual(self.run_statuses(), ["finished", "finished", "finished"])
        self.assertEqual(self.count_rows("jobs"), 6)

        for row_number in (2, 3, 4):
            self.assertEqual(self.board_cell(board_service, row_number, STATUS_COLUMN), "DONE")
            self.assertEqual(
                self.writes_to(board_service, BOARD_TAB, f"C{row_number}"),
                [[["IN PROGRESS"]], [["DONE"]]],
            )
            progress = self.writes_to(board_service, BOARD_TAB, f"E{row_number}")
            self.assertEqual(progress[0], [["starting"]])
            self.assertTrue(re.fullmatch(r"run \d+: 0/2", progress[1][0][0]))
            self.assertTrue(re.fullmatch(r"run \d+: 2 rows, \$0\.02", progress[-1][0][0]))
            output_link = self.board_cell(board_service, row_number, OUTPUT_COLUMN)
            self.assertIn("/edit#gid=", output_link)

        for service in file_services:
            sheet_id = next(iter(service.sheets))
            output_rows = service.sheets[sheet_id]["Output"]
            self.assertEqual(output_rows[0][0], "row_index")
            self.assertEqual(len(output_rows), 3)

    def test_status_is_set_to_in_progress_before_any_job_of_that_file_is_processed(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)
        events = []
        board_service.on_write = lambda write: events.append(("write", write["range"], write["values"]))

        def fake_run_workers(*args, **kwargs):
            events.append(("jobs",))
            run_id = args[5]
            return ({"run_id": run_id, "processed": 0, "failed": 0, "warnings": 0,
                     "cost_usd": 0.0, "stopped_early": False, "jobs_left": 0}, None)

        with patch("enrichment.board_runner.run_workers", side_effect=fake_run_workers):
            _, error = self.run_the_board(board_service, [file_service])

        self.assertIsNone(error)
        status_index = None
        jobs_index = None
        for index, event in enumerate(events):
            if event[0] == "write" and event[1] == f"'{BOARD_TAB}'!C2" and event[2] == [["IN PROGRESS"]]:
                status_index = index
            if event[0] == "jobs":
                jobs_index = index
        self.assertIsNotNone(status_index)
        self.assertIsNotNone(jobs_index)
        self.assertLess(status_index, jobs_index)

    def test_no_more_than_files_option_run_at_the_same_time(self):
        links = [self.file_link(f"file-{number}") for number in range(6)]
        board_service = self.make_board(links)
        file_services = [self.make_file_service("shared") for _ in range(2)]
        state = {"current": 0, "maximum": 0}
        lock = threading.Lock()

        def fake_run_file(*args, **kwargs):
            with lock:
                state["current"] += 1
                state["maximum"] = max(state["maximum"], state["current"])
            time.sleep(0.05)
            with lock:
                state["current"] -= 1
            file_row = args[4]
            return {"row_index": file_row["row_index"], "status": "done", "run_id": None,
                    "rows": 0, "cost_usd": 0.0, "error": None}

        with patch("enrichment.board_runner.run_file", side_effect=fake_run_file):
            summary, error = self.run_the_board(board_service, file_services, workers=1)

        self.assertIsNone(error)
        self.assertEqual(state["maximum"], 2)
        self.assertEqual(summary["done"], 6)

    def test_a_file_that_cannot_be_opened_becomes_error_and_the_others_finish(self):
        links = [self.file_link("file-0"), self.file_link("missing"), self.file_link("file-2")]
        board_service = self.make_board(links)
        shared = {
            "file-0": {"Final": complaint_rows(2, "file-0")},
            "file-2": {"Final": complaint_rows(2, "file-2")},
        }
        file_services = [FakeService(shared) for _ in range(3)]

        summary, error = self.run_the_board(board_service, file_services)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 2)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(board_service, 3, STATUS_COLUMN), "ERROR")
        self.assertEqual(self.board_cell(board_service, 4, STATUS_COLUMN), "DONE")
        self.assertTrue(self.board_cell(board_service, 3, PROGRESS_COLUMN).startswith("board:"))

    def test_a_file_without_a_complaint_link_column_becomes_error(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_services = [FakeService({"file-0": {"Final": [["Case"], ["A v B"]]}})]

        summary, error = self.run_the_board(board_service, file_services)

        self.assertIsNone(error)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "ERROR")
        self.assertIn("Complaint Link", self.board_cell(board_service, 2, PROGRESS_COLUMN))
        self.assertEqual(self.count_rows("runs"), 0)

    def test_an_existing_output_tab_is_not_overwritten(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = FakeService({"file-0": {
            "Final": complaint_rows(1, "file-0"),
            "Output": [["row_index", "expert"], ["2", "an earlier run"]],
        }})

        summary, error = self.run_the_board(board_service, [file_service])

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        with self.pool.connection() as conn:
            run_id = conn.execute("SELECT id FROM runs").fetchone()[0]
        old_output = file_service.sheets["file-0"]["Output"]
        self.assertEqual(old_output[1], ["2", "an earlier run"])
        new_tab = f"Output run {run_id}"
        self.assertIn(new_tab, file_service.sheets["file-0"])
        gid = file_service.gids[("file-0", new_tab)]
        self.assertIn(f"#gid={gid}", self.board_cell(board_service, 2, OUTPUT_COLUMN))

    def test_progress_is_written_at_start_and_end_when_the_file_finishes_quickly(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_services = [self.make_file_service("file-0", rows=60)]

        summary, error = self.run_the_board(board_service, file_services, workers=4)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        progress = [values[0][0] for values in self.writes_to(board_service, BOARD_TAB, "E2")]
        run_id = re.fullmatch(r"run (\d+): 0/60", progress[1]).group(1)
        self.assertEqual(progress[0], "starting")
        self.assertEqual(progress[1], f"run {run_id}: 0/60")
        self.assertEqual(len(progress), 3)
        self.assertEqual(progress[-1], f"run {run_id}: 60 rows, $0.60")

    def test_small_file_shows_progress_before_it_is_done(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)

        _summary, error = self.run_the_board(board_service, [file_service], workers=1)

        self.assertIsNone(error)
        run_id = self.run_ids()[0]
        progress = [values[0][0] for values in self.writes_to(board_service, BOARD_TAB, "E2")]
        self.assertEqual(progress[0], "starting")
        self.assertEqual(progress[1], f"run {run_id}: 0/2")
        self.assertEqual(progress[-1], f"run {run_id}: 2 rows, $0.02")
        self.assertNotEqual(progress[1], progress[-1])

    def test_file_with_rows_from_an_older_prompt_stays_not_started_by_default(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")
        openrouter = FakeOpenRouter()

        summary, error = self.run_the_board(board_service, [file_service], openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["prompt_changed"], 1)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.writes_to(board_service, BOARD_TAB, "C2"), [])
        progress = self.board_cell(board_service, 2, PROGRESS_COLUMN)
        self.assertIn("2 rows were scored with an older prompt", progress)
        self.assertIn("--redo-changed", progress)
        self.assertIn("--keep-old", progress)
        self.assertEqual(openrouter.calls, 0)
        self.assertEqual(self.count_rows("runs"), 0)
        self.assertEqual(self.count_rows("jobs"), 0)

    def test_redo_changed_extracts_older_prompt_rows_again(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")
        openrouter = FakeOpenRouter()

        summary, error = self.run_the_board(board_service, [file_service], openrouter=openrouter,
                                            prompt_change="redo")

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(openrouter.calls, 2)
        with self.pool.connection() as conn:
            versions = conn.execute("SELECT prompt_version FROM extracts ORDER BY url").fetchall()
        self.assertEqual([row[0] for row in versions], ["v1", "v1"])

    def test_keep_old_uses_the_older_answers_without_llm_calls(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")
        openrouter = FakeOpenRouter()

        summary, error = self.run_the_board(board_service, [file_service], openrouter=openrouter,
                                            prompt_change="keep")

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(openrouter.calls, 0)
        with self.pool.connection() as conn:
            versions = conn.execute("SELECT prompt_version FROM extracts ORDER BY url").fetchall()
        self.assertEqual([row[0] for row in versions], ["an-older-prompt", "an-older-prompt"])

    def test_saved_answers_without_fit_never_hold_a_file_back(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=1)
        self.seed_cached("https://example.com/file-0/0.pdf", fit=None)
        openrouter = FakeOpenRouter()

        summary, error = self.run_the_board(board_service, [file_service], openrouter=openrouter)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(openrouter.calls, 1)

    def test_board_dry_run_counts_a_saved_answer_without_fit_as_new(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=1)
        self.seed_cached("https://example.com/file-0/0.pdf", prompt_version="v1", fit=None)

        summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["new"], 1)
        self.assertEqual(summary["cached"], 0)

    def test_single_run_dry_run_counts_a_saved_answer_without_fit_as_new(self):
        file_service = self.make_file_service("file-0", rows=1)
        self.seed_cached("https://example.com/file-0/0.pdf", prompt_version="v1", fit=None)

        with patch("enrichment.pipeline.load_prompts", return_value=(PROMPTS, None)):
            summary, error = run_pipeline(
                self.pool, file_service, None, FakeOpenRouter(), self.file_link("file-0"), EXPERT, None, None,
                2, None, False, "stop", True, None, 1,
            )

        self.assertIsNone(error)
        self.assertEqual(summary["new"], 1)
        self.assertEqual(summary["cached"], 0)

    def test_run_settings_store_the_board_prompt_change_mode(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=1)

        _, error = self.run_the_board(board_service, [file_service], prompt_change="keep")

        self.assertIsNone(error)
        with self.pool.connection() as conn:
            settings = conn.execute("SELECT settings FROM runs").fetchone()[0]
        self.assertEqual(settings["prompt_change"], "keep")

    def test_dry_run_plan_line_shows_prompt_changed_rows(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)
        for offset in range(2):
            self.seed_cached(f"https://example.com/file-0/{offset}.pdf")

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["would_stay_not_started"], 1)
        output = "\n".join(captured.output)
        self.assertIn("2 prompt changed", output)
        self.assertIn("NOT STARTED", output)
        self.assertEqual(board_service.writes, [])
        self.assertEqual(file_service.writes, [])
        self.assertEqual(self.count_rows("runs"), 0)

    def test_board_cost_limit_stops_new_files_and_leaves_their_rows_not_started(self):
        links = [self.file_link(f"file-{number}") for number in range(3)]
        board_service = self.make_board(links)
        shared = {f"file-{number}": {"Final": complaint_rows(10, f"file-{number}")} for number in range(3)}
        file_services = [FakeService(shared)]

        summary, error = self.run_the_board(board_service, file_services, workers=1, max_cost=0.01)

        self.assertIsNone(error)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(summary["left_not_started"], 2)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "IN PROGRESS")
        self.assertTrue(self.board_cell(board_service, 2, PROGRESS_COLUMN).startswith("stopped at cost limit"))
        self.assertEqual(self.board_cell(board_service, 3, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.board_cell(board_service, 4, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.writes_to(board_service, BOARD_TAB, "C3"), [])
        self.assertEqual(self.writes_to(board_service, BOARD_TAB, "C4"), [])
        self.assertEqual(self.run_statuses(), ["stopped"])
        with self.pool.connection() as conn:
            statuses = conn.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall()
        self.assertEqual(dict(statuses), {"done": 1, "queued": 9})

    def test_dry_run_writes_nothing_to_any_sheet_or_the_database(self):
        links = [self.file_link(f"file-{number}") for number in range(2)]
        board_service = self.make_board(links)
        file_services = [self.make_file_service(f"file-{number}") for number in range(2)]

        summary, error = self.run_the_board(board_service, file_services, dry_run=True)

        self.assertIsNone(error)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["rows"], 4)
        self.assertAlmostEqual(summary["estimated_cost_usd"], 4 * COST_PER_ROW, places=4)
        self.assertEqual(board_service.writes, [])
        for service in file_services:
            self.assertEqual(service.writes, [])
        self.assertEqual(self.count_rows("runs"), 0)
        self.assertEqual(self.count_rows("jobs"), 0)

    def test_board_dry_run_total_leaves_out_no_pdf_rows(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = FakeService({"file-0": {"Final": [
            ["Complaint Link", "Case"],
            ["https://formsite.com/form/1", "case a"],
            ["https://example.com/file-0/0.pdf", "case b"],
        ]}})

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["rows"], 2)
        self.assertEqual(summary["new"], 1)
        self.assertEqual(summary["no_pdf"], 1)
        self.assertAlmostEqual(summary["estimated_cost_usd"], COST_PER_ROW, places=4)
        output = "\n".join(captured.output)
        self.assertIn("1 new", output)
        self.assertIn("1 no pdf", output)

    def test_each_file_thread_only_uses_its_own_sheets_service(self):
        links = [self.file_link(f"file-{number}") for number in range(4)]
        board_service = self.make_board(links)
        shared = {f"file-{number}": {"Final": complaint_rows(1, f"file-{number}")} for number in range(4)}
        file_services = [FakeService(shared) for _ in range(2)]

        summary, error = self.run_the_board(board_service, file_services, workers=1)

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 4)
        for service in file_services:
            self.assertEqual(len(service.threads), 1)

    def test_run_file_stores_the_board_row_on_the_run(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=1)

        _, error = self.run_the_board(board_service, [file_service])

        self.assertIsNone(error)
        run_id = self.run_ids()[0]
        self.assertEqual(self.run_settings(run_id)["board"], {
            "sheet_id": BOARD_SHEET,
            "tab": BOARD_TAB,
            "row_index": 2,
            "expert_label": LABEL,
        })

    def test_resumed_board_run_ends_with_done_progress_and_output_link(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=6, max_cost=0.01)
        service = self.merge_services(board_service, file_service)

        summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(service, 2, PROGRESS_COLUMN),
                         f"run {run_id}: 6 rows, $0.06")
        self.assertIn("/edit#gid=", self.board_cell(service, 2, OUTPUT_COLUMN))
        self.assertEqual(self.run_status_of(run_id), "finished")
        self.assertEqual(self.job_counts(run_id), {"done": 6})

    def test_resumed_board_run_writes_live_progress(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=6, max_cost=0.01)
        service = self.merge_services(board_service, file_service)
        tick = {"now": 0.0}

        def fake_now() -> float:
            tick["now"] += 20.0
            return tick["now"]

        with patch("enrichment.board_runner.now_seconds", side_effect=fake_now):
            summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        progress = [values[0][0] for values in self.writes_to(service, BOARD_TAB, "E2")]
        self.assertIn(f"run {run_id}: 1/6", progress)
        self.assertIn(f"run {run_id}: 2/6", progress)
        self.assertEqual(progress[-1], f"run {run_id}: 6 rows, $0.06")

    def test_resume_finds_the_row_when_it_moved(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=3, max_cost=0.01)
        board_service.sheets[BOARD_SHEET][BOARD_TAB].insert(
            1, ["Another file", "Open file", "DONE", "2026-11-20"],
        )
        moved_link = board_service.links.pop((BOARD_SHEET, BOARD_TAB, 1, 1))
        board_service.links[(BOARD_SHEET, BOARD_TAB, 2, 1)] = moved_link
        service = self.merge_services(board_service, file_service)

        summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(service, 2, PROGRESS_COLUMN), "")
        self.assertEqual(self.board_cell(service, 3, STATUS_COLUMN), "DONE")
        self.assertEqual(self.board_cell(service, 3, PROGRESS_COLUMN),
                         f"run {run_id}: 3 rows, $0.03")
        self.assertEqual(self.run_status_of(run_id), "finished")

    def test_resume_without_a_matching_row_still_finishes_the_run(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=3, max_cost=0.01)
        board_service.links[(BOARD_SHEET, BOARD_TAB, 1, 1)] = self.file_link("another-file")
        service = self.merge_services(board_service, file_service)
        before = [list(row) for row in service.sheets[BOARD_SHEET][BOARD_TAB]]

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.run_status_of(run_id), "finished")
        self.assertEqual(self.job_counts(run_id), {"done": 3})
        self.assertEqual(service.sheets[BOARD_SHEET][BOARD_TAB], before)
        self.assertIn("without board updates", "\n".join(captured.output))

    def test_resume_with_two_matching_rows_writes_nothing_on_the_board(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=3, max_cost=0.01)
        anchor = self.file_link("file-0")
        board_service.sheets[BOARD_SHEET][BOARD_TAB] = [
            list(HEADERS),
            ["Another file", "Open file", "NOT STARTED", "2026-11-20"],
            [LABEL, "Open file", "NOT STARTED", "2026-11-20"],
            [LABEL, "Open file", "NOT STARTED", "2026-11-20"],
        ]
        board_service.links = {
            (BOARD_SHEET, BOARD_TAB, 2, 1): anchor,
            (BOARD_SHEET, BOARD_TAB, 3, 1): anchor,
        }
        service = self.merge_services(board_service, file_service)
        before = [list(row) for row in service.sheets[BOARD_SHEET][BOARD_TAB]]

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "done")
        self.assertEqual(self.run_status_of(run_id), "finished")
        self.assertEqual(service.sheets[BOARD_SHEET][BOARD_TAB], before)
        self.assertIn("2 board rows hold", "\n".join(captured.output))

    def test_resume_stopped_by_cost_limit_stays_in_progress_with_a_resume_hint(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=6, max_cost=0.01)
        service = self.merge_services(board_service, file_service)

        summary, error = self.resume_the_board(service, run_id, max_cost=0.01)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "IN PROGRESS")
        progress = self.board_cell(service, 2, PROGRESS_COLUMN)
        self.assertIn("stopped at cost limit", progress)
        self.assertIn(f"--resume {run_id}", progress)
        self.assertEqual(self.job_counts(run_id), {"done": 2, "queued": 4})

    def test_resume_export_failure_marks_error_with_export_hint(self):
        board_service, file_service, run_id = self.stop_a_board_file(rows=3, max_cost=0.02)
        service = self.merge_services(board_service, file_service)

        with patch("enrichment.board_runner.export_run", return_value=(None, "export: boom")):
            summary, error = self.resume_the_board(service, run_id)

        self.assertIsNone(error)
        self.assertEqual(summary["status"], "error")
        self.assertEqual(self.board_cell(service, 2, STATUS_COLUMN), "ERROR")
        progress = self.board_cell(service, 2, PROGRESS_COLUMN)
        self.assertIn("export: boom", progress)
        self.assertIn(f"--resume {run_id}", progress)
        self.assertIn(f"--export {run_id}", progress)

    def test_file_becomes_done_when_the_connection_broke_before_the_upload(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)

        def break_before_the_upload(range_name: str, values: list | None) -> None:
            if range_name.startswith("'Output'!"):
                file_service.on_execute = None
                raise BrokenPipeError(32, "Broken pipe")

        file_service.on_execute = break_before_the_upload

        with patch("enrichment.sheets_retry.time.sleep"):
            summary, error = self.run_the_board(board_service, [file_service])

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(self.run_statuses(), ["finished"])
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")
        self.assertIn("/edit#gid=", self.board_cell(board_service, 2, OUTPUT_COLUMN))

    def test_board_status_is_right_when_its_own_connection_broke(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)

        def break_on_the_done_status(range_name: str, values: list | None) -> None:
            if range_name == f"'{BOARD_TAB}'!C2" and values == [["DONE"]]:
                board_service.on_execute = None
                raise BrokenPipeError(32, "Broken pipe")

        board_service.on_execute = break_on_the_done_status

        with patch("enrichment.sheets_retry.time.sleep"):
            summary, error = self.run_the_board(board_service, [file_service])

        self.assertIsNone(error)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["errors"], 0)
        statuses = [values[0][0] for values in self.writes_to(board_service, BOARD_TAB, "C2")]
        self.assertNotIn("ERROR", statuses)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")

    def test_only_chosen_rows_run_and_the_others_are_untouched(self):
        links = [self.file_link(f"file-{number}") for number in range(3)]
        board_service = self.make_board(links)
        shared = {f"file-{number}": {"Final": complaint_rows(2, f"file-{number}")} for number in range(3)}
        file_services = [FakeService(shared)]

        summary, error = self.run_the_board(board_service, file_services, rows_wanted=[2])

        self.assertIsNone(error)
        self.assertEqual(summary["files"], 1)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["not_chosen"], 2)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(self.count_rows("runs"), 1)
        self.assertEqual(self.count_rows("jobs"), 2)
        self.assertEqual(self.board_cell(board_service, 2, STATUS_COLUMN), "DONE")
        for row_number in (3, 4):
            self.assertEqual(self.board_cell(board_service, row_number, STATUS_COLUMN), "NOT STARTED")
            self.assertEqual(self.writes_to(board_service, BOARD_TAB, f"C{row_number}"), [])
            self.assertEqual(self.writes_to(board_service, BOARD_TAB, f"E{row_number}"), [])

    def test_bad_row_choice_writes_nothing_and_creates_no_run(self):
        board_service = self.make_board([self.file_link("file-0"), self.file_link("file-1")],
                                        statuses=["NOT STARTED", "DONE"])
        file_services = [self.make_file_service("file-0")]
        before = [list(row) for row in board_service.sheets[BOARD_SHEET][BOARD_TAB]]

        summary, error = self.run_the_board(board_service, file_services, rows_wanted=[3])

        self.assertIsNone(summary)
        self.assertIn("row 3: status is 'DONE'", error)
        self.assertEqual(board_service.writes, [])
        self.assertEqual(board_service.sheets[BOARD_SHEET][BOARD_TAB], before)
        self.assertEqual(self.count_rows("runs"), 0)
        self.assertEqual(self.count_rows("jobs"), 0)

    def test_summary_counts_not_chosen_apart_from_skipped(self):
        rows = [
            list(HEADERS),
            [LABEL, "Open file", "NOT STARTED", "2026-11-20"],
            [LABEL, "Open file", "DONE", "2026-11-20"],
            ["Unknown Expert", "Open file", "NOT STARTED", "2026-11-20"],
        ]
        links = {
            (BOARD_SHEET, BOARD_TAB, 1, 1): self.file_link("file-0"),
            (BOARD_SHEET, BOARD_TAB, 2, 1): self.file_link("file-0"),
            (BOARD_SHEET, BOARD_TAB, 3, 1): self.file_link("file-0"),
        }
        board_service = FakeService({BOARD_SHEET: {BOARD_TAB: rows}}, links)
        before = [list(row) for row in rows]
        file_services = [self.make_file_service("file-0", rows=1)]

        chosen_summary, error = self.run_the_board(board_service, file_services, rows_wanted=[2])

        self.assertIsNone(error)
        self.assertEqual(chosen_summary["not_chosen"], 2)
        self.assertEqual(chosen_summary["skipped"], 0)

        again = FakeService({BOARD_SHEET: {BOARD_TAB: before}}, dict(links))
        all_summary, error = self.run_the_board(again, file_services)

        self.assertIsNone(error)
        self.assertEqual(all_summary["not_chosen"], 0)
        self.assertEqual(all_summary["skipped"], 2)

    def test_dry_run_plans_only_chosen_rows(self):
        links = [self.file_link(f"file-{number}") for number in range(2)]
        board_service = self.make_board(links)
        file_services = [self.make_file_service(f"file-{number}") for number in range(2)]

        summary, error = self.run_the_board(board_service, file_services, dry_run=True,
                                            rows_wanted=[2])

        self.assertIsNone(error)
        self.assertEqual(summary["files"], 1)
        self.assertEqual(summary["rows"], 2)
        self.assertEqual(summary["not_chosen"], 1)
        self.assertEqual(board_service.writes, [])
        self.assertEqual(file_services[1].reads, [])
        self.assertEqual(file_services[1].writes, [])
        self.assertEqual(self.count_rows("runs"), 0)

    def test_chosen_rows_still_respect_the_cost_limit(self):
        links = [self.file_link(f"file-{number}") for number in range(3)]
        board_service = self.make_board(links)
        shared = {f"file-{number}": {"Final": complaint_rows(10, f"file-{number}")} for number in range(3)}
        file_services = [FakeService(shared)]

        summary, error = self.run_the_board(board_service, file_services, workers=1,
                                            max_cost=0.01, rows_wanted=[2, 3])

        self.assertIsNone(error)
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["stopped"], 1)
        self.assertEqual(summary["left_not_started"], 1)
        self.assertEqual(summary["not_chosen"], 1)
        self.assertEqual(self.board_cell(board_service, 3, STATUS_COLUMN), "NOT STARTED")
        self.assertEqual(self.writes_to(board_service, BOARD_TAB, "C3"), [])
        self.assertEqual(self.writes_to(board_service, BOARD_TAB, "C4"), [])

    def test_dry_run_warns_about_a_tab_with_results(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = FakeService({"file-0": {
            "Final": complaint_rows(2, "file-0"),
            "Sheet1": [["pdf_url", "expert_fit"], ["https://example.com/a.pdf", "strong_fit"]],
        }})

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["with_results"], 1)
        self.assertIn("row 2: already holds results in tab 'Sheet1'", "\n".join(captured.output))

    def test_file_with_one_tab_makes_no_extra_read(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = self.make_file_service("file-0", rows=2)

        summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["with_results"], 0)
        self.assertEqual(len(file_service.reads), 1)

    def test_unreadable_tab_does_not_fail_the_file(self):
        board_service = self.make_board([self.file_link("file-0")])
        file_service = FakeService(
            {"file-0": {
                "Final": complaint_rows(2, "file-0"),
                "Sheet1": [["pdf_url", "expert_fit"], ["https://example.com/a.pdf", "strong_fit"]],
            }},
            unreadable={("file-0", "Sheet1")},
        )

        with self.assertLogs(level="WARNING") as captured:
            summary, error = self.run_the_board(board_service, [file_service], dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["files"], 1)
        self.assertEqual(summary["with_results"], 0)
        self.assertIn("cannot read", "\n".join(captured.output))

    def test_total_counts_files_with_results(self):
        links = [self.file_link(f"file-{number}") for number in range(2)]
        board_service = self.make_board(links)
        shared = {
            "file-0": {
                "Final": complaint_rows(2, "file-0"),
                "Sheet1": [["pdf_url", "expert_fit"], ["https://example.com/a.pdf", "strong_fit"]],
            },
            "file-1": {"Final": complaint_rows(2, "file-1")},
        }
        file_services = [FakeService(shared)]

        with self.assertLogs(level="INFO") as captured:
            summary, error = self.run_the_board(board_service, file_services, dry_run=True)

        self.assertIsNone(error)
        self.assertEqual(summary["with_results"], 1)
        self.assertIn("1 files already hold results", "\n".join(captured.output))


class TestProgressWriter(unittest.TestCase):

    def test_progress_is_written_at_most_every_15_seconds(self):
        writes = []
        times = iter([100.0, 110.0, 114.9, 115.0, 115.1, 130.0])
        writer = ProgressWriter(
            write_cell=lambda row, column, text: None,
            try_write_cell=lambda row, column, text: writes.append((row, column, text)) or True,
            clock=lambda: next(times),
        )
        writer.start(2, 4, "run 1: 0/10")

        writer.live(2, 4, "run 1: 1/10")
        writer.live(2, 4, "run 1: 2/10")
        writer.live(2, 4, "run 1: 3/10")
        writer.live(2, 4, "run 1: 4/10")
        writer.live(2, 4, "run 1: 5/10")

        self.assertEqual(writes, [
            (2, 4, "run 1: 3/10"),
            (2, 4, "run 1: 5/10"),
        ])

    def test_progress_write_is_skipped_when_the_board_is_busy(self):
        busy = {"value": True}
        writes = []
        clock = {"now": 0.0}

        def try_write_cell(row, column, text) -> bool:
            if busy["value"]:
                return False
            writes.append((row, column, text))
            return True

        writer = ProgressWriter(
            write_cell=lambda row, column, text: None,
            try_write_cell=try_write_cell,
            clock=lambda: clock["now"],
        )
        writer.start(2, 4, "run 1: 0/5")
        clock["now"] = 20.0
        written = writer.live(2, 4, "run 1: 1/5")
        busy["value"] = False
        clock["now"] = 21.0
        written_later = writer.live(2, 4, "run 1: 2/5")

        self.assertFalse(written)
        self.assertTrue(written_later)
        self.assertEqual(writes, [(2, 4, "run 1: 2/5")])

    def test_final_status_waits_for_the_board_lock(self):
        lock = threading.Lock()
        written = threading.Event()

        def write_cell(row: int, column: int, text: str) -> None:
            with lock:
                written.set()

        writer = ProgressWriter(
            write_cell=write_cell,
            try_write_cell=lambda row, column, text: True,
            clock=lambda: 0.0,
        )
        lock.acquire()
        try:
            thread = threading.Thread(target=writer.finish, args=(2, 2, "DONE"))
            thread.start()
            self.assertFalse(written.wait(0.1))
        finally:
            lock.release()

        self.assertTrue(written.wait(1))
        thread.join()

