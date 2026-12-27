import http.client
import unittest
from pathlib import Path
from unittest.mock import patch

import httplib2
from googleapiclient.errors import HttpError

from enrichment.sheets import (
    GOOGLE_ERRORS,
    chunk_rows,
    clear_range,
    column_letter,
    dicts_to_rows,
    ensure_tab,
    get_sheet_links,
    get_sheet_values,
    get_tabs,
    leftover_ranges,
    merge_header,
    quote_tab,
    rows_to_dicts,
    update_cell,
    update_row,
    write_rows,
    write_table,
)


class TestRowsToDicts(unittest.TestCase):

    def test_short_row_is_padded(self):
        values = [
            ["name", "email", "firm"],
            ["Ali", "ali@x.com"],
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = [
            {"row_index": 2, "name": "Ali", "email": "ali@x.com", "firm": ""},
        ]
        self.assertEqual(result, expected)
    
    def test_long_row_is_truncated(self):
        values = [
            ["name", "email", "firm"],
            ["Ali", "ali@x.com", "X Corp", "Engineer"],
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = [
            {"row_index": 2, "name": "Ali", "email": "ali@x.com", "firm": "X Corp"},
        ]
        self.assertEqual(result, expected)
    
    def test_empty_tab_returns_no_header_error(self):
        result, error = rows_to_dicts([])
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_blank_first_row_returns_no_header_error(self):
        result, error = rows_to_dicts([[], ["Ali", "ali@x.com"]])
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    def test_header_row_only(self):
        values = [
            ["name", "email", "firm"],
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = []
        self.assertEqual(result, expected)

    def test_multiple_rows(self):
        values = [
            ["name", "email", "firm"],
            ["Ali", "ali@x.com", "X Corp"],
            ["Sara", "sara@y.com", "Y Inc"],
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = [
            {"row_index": 2, "name": "Ali", "email": "ali@x.com", "firm": "X Corp"},
            {"row_index": 3, "name": "Sara", "email": "sara@y.com", "firm": "Y Inc"},
        ]
        self.assertEqual(result, expected)
    def test_row_with_empty_cells(self):
        values = [
            ["name", "email", "firm"],
            ["Ali", "", "X Corp"],
            ["", "sara@y.com", ""],
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = [
            {"row_index": 2, "name": "Ali", "email": "", "firm": "X Corp"},
            {"row_index": 3, "name": "", "email": "sara@y.com", "firm": ""},
        ]
        self.assertEqual(result, expected)
    def test_row_with_empty_cells_and_missing_columns(self):
        values = [
            ["name", "email", "firm"],
            ["Ali", "", "X Corp"],
            ["Sara", "sara@y.com", ""],
            ["John", "john@z.com", "Z Ltd"],
            ["", "", ""],
            []
        ]
        result, error = rows_to_dicts(values)
        self.assertIsNone(error)
        expected = [
            {"row_index": 2, "name": "Ali", "email": "", "firm": "X Corp"},
            {"row_index": 3, "name": "Sara", "email": "sara@y.com", "firm": ""},
            {"row_index": 4, "name": "John", "email": "john@z.com", "firm": "Z Ltd"},
            {"row_index": 5, "name": "", "email": "", "firm": ""},
            {"row_index": 6, "name": "", "email": "", "firm": ""},
        ]
        self.assertEqual(result, expected)


class TestDictsToRows(unittest.TestCase):
    
    def test_dicts_to_rows(self):
        dicts = [
            {"row_index": 2, "name": "Ali", "email": "ali@x.com", "firm": "X Corp"},
            {"row_index": 3, "name": "Sara", "email": "sara@y.com", "firm": "Y Inc"},
        ]
        header_row = ["name", "email", "firm"]
        result = dicts_to_rows(dicts, header_row)
        expected = [
            ["Ali", "ali@x.com", "X Corp"],
            ["Sara", "sara@y.com", "Y Inc"],
        ]
        self.assertEqual(result, expected)

    def test_dicts_to_rows_with_missing_keys(self):
        dicts = [
            {"row_index": 2, "name": "Ali", "email": "ali@x.com"},
            {"row_index": 3, "name": "Sara", "firm": "Y Inc"},
        ]
        header_row = ["name", "email", "firm"]
        result = dicts_to_rows(dicts, header_row)
        expected = [
            ["Ali", "ali@x.com", ""],
            ["Sara", "", "Y Inc"],
        ]
        self.assertEqual(result, expected)

    def test_dicts_to_rows_empty_dicts(self):
        dicts = []
        header_row = ["name", "email", "firm"]
        result = dicts_to_rows(dicts, header_row)
        expected = []
        self.assertEqual(result, expected)

class TestMergeHeader(unittest.TestCase):

    def test_empty_sheet_takes_all_new_keys(self):
        result = merge_header([], ["name", "email"])
        self.assertEqual(result, ["name", "email"])

    def test_no_new_keys_changes_nothing(self):
        result = merge_header(["name", "email"], ["email", "name"])
        self.assertEqual(result, ["name", "email"])

    def test_new_key_goes_to_the_end(self):
        result = merge_header(["name", "email"], ["name", "phone"])
        self.assertEqual(result, ["name", "email", "phone"])

    def test_duplicate_new_keys_added_once(self):
        result = merge_header(["name"], ["phone", "email", "phone"])
        self.assertEqual(result, ["name", "phone", "email"])

    def test_existing_list_is_not_modified(self):
        existing = ["name"]
        merge_header(existing, ["phone"])
        self.assertEqual(existing, ["name"])


class TestChunkRows(unittest.TestCase):

    def test_rows_split_into_batches_of_size(self):
        result = chunk_rows([[1], [2], [3], [4], [5]], 2)
        self.assertEqual(result, [[[1], [2]], [[3], [4]], [[5]]])

    def test_rows_under_size_stay_in_one_batch(self):
        result = chunk_rows([[1], [2]], 500)
        self.assertEqual(result, [[[1], [2]]])

    def test_no_rows_gives_no_batches(self):
        self.assertEqual(chunk_rows([], 500), [])


class TestQuoteTab(unittest.TestCase):

    def test_plain_name_is_quoted(self):
        self.assertEqual(quote_tab("Final"), "'Final'")

    def test_name_with_spaces_is_quoted(self):
        self.assertEqual(quote_tab("Client Leads"), "'Client Leads'")

    def test_single_quote_in_name_is_doubled(self):
        self.assertEqual(quote_tab("Client's Leads"), "'Client''s Leads'")


class FakeResponse:
    status = 500
    reason = "Server Error"


def http_error() -> HttpError:
    return HttpError(FakeResponse(), b'{"error": {"message": "boom"}}')


def rate_limit_error() -> HttpError:
    return HttpError(
        resp=httplib2.Response({"status": 429}),
        content=b'{"error": {"message": "Quota exceeded for quota metric \'Read requests\'"}}',
    )


class FakeRequest:

    def __init__(self, result: dict | None = None):
        self.result = result or {}

    def execute(self) -> dict:
        return self.result


class FakeValues:

    def __init__(self, calls: list, error: Exception | None):
        self.calls = calls
        self.error = error

    def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict) -> FakeRequest:
        if self.error:
            raise self.error
        self.calls.append({
            "range": range,
            "valueInputOption": valueInputOption,
            "values": body["values"],
        })
        return FakeRequest()


class FakeSpreadsheets:

    def __init__(self, calls: list, tabs: list, error: Exception | None):
        self.calls = calls
        self.tabs = tabs
        self.error = error

    def values(self) -> FakeValues:
        return FakeValues(self.calls, self.error)

    def get(self, spreadsheetId: str, fields: str) -> FakeRequest:
        sheets = []
        for index, title in enumerate(self.tabs):
            sheets.append({"properties": {"title": title, "sheetId": index,
                                          "gridProperties": {"rowCount": 1000}}})
        return FakeRequest({"sheets": sheets})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> FakeRequest:
        title = body["requests"][0]["addSheet"]["properties"]["title"]
        self.tabs.append(title)
        return FakeRequest()


class FakeService:

    def __init__(self, tabs: list | None = None, error: Exception | None = None):
        self.calls = []
        self.tabs = list(tabs or [])
        self.error = error

    def spreadsheets(self) -> FakeSpreadsheets:
        return FakeSpreadsheets(self.calls, self.tabs, self.error)


class FakeLimitedValues:

    def __init__(self, service: "FakeLimitedService"):
        self.service = service

    def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict) -> FakeRequest:
        start_row = int(range.split("!A")[1])
        if start_row > self.service.grid_rows:
            raise HttpError(FakeResponse(), b'{"error": {"message": "exceeds grid limits"}}')
        # Like Google: a write that starts inside the grid grows it as far as it reaches
        self.service.grid_rows = max(self.service.grid_rows, start_row + len(body["values"]) - 1)
        self.service.written.extend(body["values"])
        return FakeRequest()


class FakeLimitedSpreadsheets:

    def __init__(self, service: "FakeLimitedService"):
        self.service = service

    def values(self) -> FakeLimitedValues:
        return FakeLimitedValues(self.service)

    def get(self, spreadsheetId: str, fields: str) -> FakeRequest:
        properties = {"title": "Output", "sheetId": 7}
        if "gridProperties" in fields:
            properties["gridProperties"] = {"rowCount": self.service.grid_rows, "columnCount": 26}
        return FakeRequest({"sheets": [
            {"properties": {"title": "Final", "sheetId": 1, "gridProperties": {"rowCount": 99999}}},
            {"properties": properties},
        ]})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> FakeRequest:
        change = body["requests"][0]["updateSheetProperties"]
        self.service.grid_changes.append(change)
        self.service.grid_rows = change["properties"]["gridProperties"]["rowCount"]
        return FakeRequest()


class FakeLimitedService:
    """A Sheets service whose Output tab has a limited number of rows, like a real new tab."""

    def __init__(self, grid_rows: int):
        self.grid_rows = grid_rows
        self.grid_changes = []
        self.written = []

    def spreadsheets(self) -> FakeLimitedSpreadsheets:
        return FakeLimitedSpreadsheets(self)


TABLE_HEADER = ["row_index", "expert"]
TABLE_ROWS = [[2, "ariel"], [3, "ariel"]]


class TestWriteTable(unittest.TestCase):

    def test_write_table_makes_one_update_call_for_a_small_table(self):
        service = FakeService(tabs=["Final"])

        written, error = write_table(service, "sheet-id", "Final", TABLE_HEADER, TABLE_ROWS)

        self.assertIsNone(error)
        self.assertEqual(len(service.calls), 1)
        self.assertEqual(written, (len(TABLE_ROWS) + 1) * len(TABLE_HEADER))

    def test_write_table_writes_the_header_in_row_one(self):
        service = FakeService(tabs=["Final"])

        write_table(service, "sheet-id", "Final", TABLE_HEADER, TABLE_ROWS)

        call = service.calls[0]
        self.assertEqual(call["range"], "'Final'!A1")
        self.assertEqual(call["valueInputOption"], "RAW")
        self.assertEqual(call["values"][0], TABLE_HEADER)
        self.assertEqual(call["values"][1:], TABLE_ROWS)

    def test_write_table_splits_a_table_over_the_cell_limit(self):
        service = FakeService(tabs=["Final"])
        rows = [[index, "ariel"] for index in range(2, 12)]

        with patch("enrichment.sheets.SHEETS_MAX_CELLS_PER_WRITE", 6):
            written, error = write_table(service, "sheet-id", "Final", TABLE_HEADER, rows)

        self.assertIsNone(error)
        self.assertGreater(len(service.calls), 1)

        expected_start_row = 1
        written_values = []
        for call in service.calls:
            self.assertEqual(call["range"], f"'Final'!A{expected_start_row}")
            values = call["values"]
            self.assertLessEqual(len(values) * len(TABLE_HEADER), 6)
            expected_start_row += len(values)
            written_values.extend(values)

        self.assertEqual(written_values, [TABLE_HEADER] + rows)
        self.assertEqual(written, (len(rows) + 1) * len(TABLE_HEADER))

    def test_table_in_parts_grows_the_tab_first(self):
        service = FakeLimitedService(grid_rows=4)
        rows = [[index, "ariel"] for index in range(2, 32)]

        with patch("enrichment.sheets.SHEETS_MAX_CELLS_PER_WRITE", 20):
            _, error = write_table(service, "sheet-id", "Output", TABLE_HEADER, rows)

        self.assertIsNone(error)
        self.assertEqual(service.written, [TABLE_HEADER] + rows)
        self.assertEqual(service.grid_changes, [{
            "properties": {"sheetId": 7, "gridProperties": {"rowCount": 31}},
            "fields": "gridProperties.rowCount",
        }])

    def test_tab_that_is_big_enough_is_not_changed(self):
        service = FakeLimitedService(grid_rows=500)
        rows = [[index, "ariel"] for index in range(2, 32)]

        with patch("enrichment.sheets.SHEETS_MAX_CELLS_PER_WRITE", 20):
            _, error = write_table(service, "sheet-id", "Output", TABLE_HEADER, rows)

        self.assertIsNone(error)
        self.assertEqual(service.grid_changes, [])
        self.assertEqual(service.grid_rows, 500)

    def test_write_table_quotes_a_tab_name_with_spaces(self):
        service = FakeService(tabs=["Output run 12"])

        write_table(service, "sheet-id", "Output run 12", TABLE_HEADER, TABLE_ROWS)

        self.assertEqual(service.calls[0]["range"], "'Output run 12'!A1")

    def test_write_table_returns_export_error_on_http_error(self):
        service = FakeService(tabs=["Final"], error=google_error(400))

        written, error = write_table(service, "sheet-id", "Final", TABLE_HEADER, TABLE_ROWS)

        self.assertIsNone(written)
        self.assertIsNotNone(error)
        self.assertTrue(error.startswith("export:"))

    def test_write_table_with_no_columns_writes_nothing(self):
        service = FakeService(tabs=["Final"])

        written, error = write_table(service, "sheet-id", "Final", [], [])

        self.assertEqual((written, error), (0, None))
        self.assertEqual(service.calls, [])


class TestColumnLetter(unittest.TestCase):

    def test_first_columns_are_single_letters(self):
        self.assertEqual(column_letter(0), "A")
        self.assertEqual(column_letter(2), "C")
        self.assertEqual(column_letter(25), "Z")

    def test_columns_after_z_use_two_letters(self):
        self.assertEqual(column_letter(26), "AA")
        self.assertEqual(column_letter(51), "AZ")
        self.assertEqual(column_letter(52), "BA")

    def test_columns_after_zz_use_three_letters(self):
        self.assertEqual(column_letter(701), "ZZ")
        self.assertEqual(column_letter(702), "AAA")


class FakeGridSpreadsheets:

    def __init__(self, row_data: list | None = None, error: Exception | None = None,
                 outcomes: list | None = None):
        self.row_data = row_data or []
        self.error = error
        self.outcomes = outcomes

    def get(self, spreadsheetId: str, ranges: list[str], includeGridData: bool,
            fields: str) -> FakeRequest:
        if self.outcomes is not None:
            return OutcomeRequest(self.outcomes, [])
        if self.error:
            raise self.error
        return FakeRequest({"sheets": [{"data": [{"rowData": self.row_data}]}]})


class FakeGridService:

    def __init__(self, row_data: list | None = None, error: Exception | None = None,
                 outcomes: list | None = None):
        self.row_data = row_data
        self.error = error
        self.outcomes = outcomes

    def spreadsheets(self) -> FakeGridSpreadsheets:
        return FakeGridSpreadsheets(self.row_data, self.error, self.outcomes)


class TestGetSheetLinks(unittest.TestCase):

    def test_hyperlinks_come_back_aligned_with_the_values_grid(self):
        row_data = [
            {"values": [{"formattedValue": "EXPERT"}, {"formattedValue": "FILE"}]},
            {"values": [{"formattedValue": "Dr. X"}, {"formattedValue": "Open file",
                                                       "hyperlink": "https://example.com/file"}]},
        ]
        service = FakeGridService(row_data)

        links, error = get_sheet_links(service, "sheet-id", "'Week'")

        self.assertIsNone(error)
        self.assertEqual(links, [["", ""], ["", "https://example.com/file"]])

    def test_a_cell_without_a_hyperlink_is_an_empty_string(self):
        row_data = [{"values": [{"formattedValue": "a"}, {"formattedValue": "b"}]}]
        service = FakeGridService(row_data)

        links, error = get_sheet_links(service, "sheet-id", "'Week'")

        self.assertIsNone(error)
        self.assertEqual(links, [["", ""]])

    def test_google_error_returns_an_error(self):
        service = FakeGridService(error=google_error(400))

        links, error = get_sheet_links(service, "sheet-id", "'Week'")

        self.assertIsNone(links)
        self.assertIsNotNone(error)


class TestUpdateCell(unittest.TestCase):

    def test_one_cell_is_written_with_a1_notation(self):
        service = FakeService(tabs=["Week"])

        written, error = update_cell(service, "sheet-id", "Week", 7, 2, "DONE")

        self.assertIsNone(error)
        self.assertTrue(written)
        self.assertEqual(service.calls, [{
            "range": "'Week'!C7",
            "valueInputOption": "RAW",
            "values": [["DONE"]],
        }])

    def test_google_error_returns_an_error(self):
        service = FakeService(tabs=["Week"], error=google_error(400))

        written, error = update_cell(service, "sheet-id", "Week", 7, 2, "DONE")

        self.assertIsNone(written)
        self.assertIsNotNone(error)


class TestUpdateRow(unittest.TestCase):

    def test_a_row_is_written_from_column_a(self):
        service = FakeService(tabs=["Week"])
        row = ["EXPERT", "FILE", "STATUS", "Progress", "Output"]

        written, error = update_row(service, "sheet-id", "Week", 1, row)

        self.assertIsNone(error)
        self.assertTrue(written)
        self.assertEqual(service.calls[0]["range"], "'Week'!A1")
        self.assertEqual(service.calls[0]["values"], [row])


class OutcomeRequest:
    """A request whose execute raises or returns the next outcome in the list."""

    def __init__(self, outcomes: list, executions: list):
        self.outcomes = outcomes
        self.executions = executions

    def execute(self) -> dict:
        self.executions.append(1)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeOutcomeService:
    """A Sheets service where each call fails or succeeds as the test says."""

    def __init__(self, get_outcomes: list | None = None, update_outcomes: list | None = None,
                 append_outcomes: list | None = None):
        self.get_outcomes = get_outcomes if get_outcomes is not None else [{"values": []}]
        self.update_outcomes = update_outcomes if update_outcomes is not None else [{}]
        self.append_outcomes = append_outcomes if append_outcomes is not None else [{}]
        self.get_executions = []
        self.append_executions = []
        self.append_bodies = []

    def spreadsheets(self) -> "FakeOutcomeService":
        return self

    def values(self) -> "FakeOutcomeService":
        return self

    def get(self, spreadsheetId: str, range: str) -> OutcomeRequest:
        return OutcomeRequest(self.get_outcomes, self.get_executions)

    def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict) -> OutcomeRequest:
        return OutcomeRequest(self.update_outcomes, [])

    def append(self, spreadsheetId: str, range: str, valueInputOption: str,
               insertDataOption: str, body: dict) -> OutcomeRequest:
        self.append_bodies.append(body["values"])
        return OutcomeRequest(self.append_outcomes, self.append_executions)


class TestSheetsRateLimit(unittest.TestCase):

    def test_get_sheet_values_survives_a_rate_limit(self):
        service = FakeOutcomeService(get_outcomes=[rate_limit_error(), {"values": [["a", "b"]]}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            values, error = get_sheet_values(service, "sheet-id", "'Week'!A1:B2")

        self.assertIsNone(error)
        self.assertEqual(values, [["a", "b"]])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5])

    def test_get_sheet_values_returns_the_error_when_the_limit_does_not_clear(self):
        service = FakeOutcomeService(get_outcomes=[rate_limit_error() for _ in range(5)])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            values, error = get_sheet_values(service, "sheet-id", "'Week'!A1:B2")

        self.assertIsNone(values)
        self.assertIn("429", error)
        self.assertEqual(len(service.get_executions), 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10, 20, 40])

    def test_write_rows_append_is_not_repeated_after_a_google_error(self):
        # A 5xx may have happened after the append, so a second one could duplicate rows.
        service = FakeOutcomeService(
            get_outcomes=[{"values": [["name"]]}],
            append_outcomes=[http_error()],
        )

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            written, error = write_rows(service, "sheet-id", "Final", [{"name": "Ali"}])

        self.assertIsNone(written)
        self.assertTrue(error.startswith("append:"))
        self.assertEqual(len(service.append_executions), 1)
        sleep.assert_not_called()

    def test_write_rows_append_is_repeated_once_after_a_rate_limit(self):
        service = FakeOutcomeService(
            get_outcomes=[{"values": [["name"]]}],
            append_outcomes=[rate_limit_error(), {}],
        )

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            written, error = write_rows(service, "sheet-id", "Final", [{"name": "Ali"}])

        self.assertIsNone(error)
        self.assertEqual(written, 1)
        self.assertEqual(len(service.append_bodies), 1)
        self.assertEqual(len(service.append_executions), 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5])


def google_error(status: int) -> HttpError:
    return HttpError(resp=httplib2.Response({"status": status}), content=b'{"error": {"message": "boom"}}')


def broken_pipe() -> BrokenPipeError:
    return BrokenPipeError(32, "Broken pipe")


class FakeTabsOutcomes:
    """A tab listing that fails or answers each outcome in turn."""

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = 0

    def spreadsheets(self) -> "FakeTabsOutcomes":
        return self

    def get(self, spreadsheetId: str, fields: str) -> OutcomeRequest:
        self.calls += 1
        return OutcomeRequest(self.outcomes, [])


class TableUpdateRequest:
    """The write lands on Google's side; the answer to update broken_part is lost."""

    def __init__(self, service: "FakeTableService", range_name: str, values: list):
        self.service = service
        self.range_name = range_name
        self.values = values

    def execute(self) -> dict:
        self.service.updates += 1
        self.service.apply(self.range_name, self.values)
        if self.service.updates == self.service.broken_part:
            raise broken_pipe()
        return {}


class FakeTableService:
    """A tab that already exists; the update numbered broken_part lands and then breaks."""

    def __init__(self, broken_part: int = 99):
        self.broken_part = broken_part
        self.updates = 0
        self.sheet = []

    def spreadsheets(self) -> "FakeTableService":
        return self

    def get(self, spreadsheetId: str, fields: str) -> FakeRequest:
        return FakeRequest({"sheets": [{"properties": {"title": "Final", "sheetId": 1,
                                                       "gridProperties": {"rowCount": 1000}}}]})

    def values(self) -> "FakeTableService":
        return self

    def update(self, spreadsheetId: str, range: str, valueInputOption: str,
               body: dict) -> TableUpdateRequest:
        return TableUpdateRequest(self, range, body["values"])

    def apply(self, range_name: str, values: list) -> None:
        start = int(range_name.rsplit("A", 1)[1])
        for offset, row in enumerate(values):
            number = start - 1 + offset
            while len(self.sheet) <= number:
                self.sheet.append([])
            self.sheet[number] = list(row)


class AddSheetRequest:
    """addSheet lands (or not), then the first answer is the service's first_error."""

    def __init__(self, service: "FakeAddSheetService", title: str):
        self.service = service
        self.title = title

    def execute(self) -> dict:
        self.service.add_calls += 1
        if self.service.add_calls == 1:
            if self.service.creates_before_first_error:
                self.service.tabs.append(self.title)
            raise self.service.first_error
        self.service.tabs.append(self.title)
        return {}


class FakeAddSheetService:
    """A service whose only tab is Final; addSheet fails once, by default with a broken connection."""

    def __init__(self, creates_before_first_error: bool, first_error: Exception | None = None):
        self.first_error = first_error if first_error is not None else broken_pipe()
        self.tabs = ["Final"]
        self.add_calls = 0
        self.creates_before_first_error = creates_before_first_error

    def spreadsheets(self) -> "FakeAddSheetService":
        return self

    def get(self, spreadsheetId: str, fields: str) -> FakeRequest:
        sheets = []
        for index, title in enumerate(self.tabs):
            sheets.append({"properties": {"title": title, "sheetId": index}})
        return FakeRequest({"sheets": sheets})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> AddSheetRequest:
        title = body["requests"][0]["addSheet"]["properties"]["title"]
        return AddSheetRequest(self, title)


class TestSheetsBrokenConnection(unittest.TestCase):

    def test_reads_survive_a_broken_connection(self):
        values_service = FakeOutcomeService(
            get_outcomes=[broken_pipe(), {"values": [["a", "b"]]}],
        )
        tabs_service = FakeTabsOutcomes([
            broken_pipe(),
            {"sheets": [{"properties": {"title": "Week", "sheetId": 1}}]},
        ])
        row_data = [{"values": [{"formattedValue": "Open file",
                                 "hyperlink": "https://example.com/file"}]}]
        grid_service = FakeGridService(outcomes=[
            broken_pipe(),
            {"sheets": [{"data": [{"rowData": row_data}]}]},
        ])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            values, values_error = get_sheet_values(values_service, "sheet-id", "'Week'")
            tabs, tabs_error = get_tabs(tabs_service, "sheet-id")
            links, links_error = get_sheet_links(grid_service, "sheet-id", "'Week'")

        self.assertIsNone(values_error)
        self.assertEqual(values, [["a", "b"]])
        self.assertIsNone(tabs_error)
        self.assertEqual(tabs, [{"title": "Week", "sheetId": 1}])
        self.assertIsNone(links_error)
        self.assertEqual(links, [["https://example.com/file"]])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 1, 1])

    def test_status_write_survives_a_broken_connection(self):
        service = FakeOutcomeService(update_outcomes=[broken_pipe(), {}])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            written, error = update_cell(service, "sheet-id", "Week", 32, 2, "DONE")

        self.assertEqual((written, error), (True, None))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_write_table_survives_a_broken_connection_in_the_second_part(self):
        service = FakeTableService(broken_part=2)
        rows = [[index, "ariel"] for index in range(2, 8)]

        with patch("enrichment.sheets.SHEETS_MAX_CELLS_PER_WRITE", 6), \
                patch("enrichment.sheets_retry.time.sleep") as sleep:
            written, error = write_table(service, "sheet-id", "Final", TABLE_HEADER, rows)

        self.assertIsNone(error)
        self.assertEqual(written, (len(rows) + 1) * len(TABLE_HEADER))
        self.assertEqual(service.sheet, [TABLE_HEADER] + rows)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_append_is_never_repeated_after_a_broken_connection(self):
        service = FakeOutcomeService(
            get_outcomes=[{"values": [["name"]]}],
            append_outcomes=[broken_pipe(), {}],
        )

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            written, error = write_rows(service, "sheet-id", "Final", [{"name": "Ali"}])

        self.assertIsNone(written)
        self.assertTrue(error.startswith("append:"))
        self.assertEqual(len(service.append_executions), 1)
        self.assertEqual(len(service.append_bodies), 1)
        sleep.assert_not_called()

    def test_ensure_tab_sees_the_tab_that_was_made_before_the_error(self):
        service = FakeAddSheetService(creates_before_first_error=True)

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            created, error = ensure_tab(service, "sheet-id", "Output")

        self.assertEqual((created, error), (True, None))
        self.assertEqual(service.add_calls, 1)
        self.assertIn("Output", service.tabs)
        sleep.assert_not_called()

    def test_ensure_tab_tries_again_when_the_tab_is_missing(self):
        service = FakeAddSheetService(creates_before_first_error=False)

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            created, error = ensure_tab(service, "sheet-id", "Output")

        self.assertEqual((created, error), (True, None))
        self.assertEqual(service.add_calls, 2)
        self.assertIn("Output", service.tabs)
        sleep.assert_not_called()

    def test_ensure_tab_looks_before_it_repeats_after_a_google_error(self):
        for landed, calls in ((True, 1), (False, 2)):
            with self.subTest(landed=landed):
                service = FakeAddSheetService(landed, google_error(503))

                with patch("enrichment.sheets_retry.time.sleep"):
                    created, error = ensure_tab(service, "sheet-id", "Output")

                self.assertEqual((created, error), (True, None))
                self.assertEqual(service.add_calls, calls)
                self.assertEqual(service.tabs, ["Final", "Output"])

    def test_ensure_tab_does_not_repeat_a_refusal(self):
        service = FakeAddSheetService(False, google_error(403))

        created, error = ensure_tab(service, "sheet-id", "Output")

        self.assertIsNone(created)
        self.assertIn("403", error)
        self.assertEqual(service.add_calls, 1)

    def test_opening_a_sheet_survives_one_503(self):
        # 2026-12-26: one 503 on opening the sheet dropped a whole file of 208 rows.
        service = FakeTabsOutcomes([
            google_error(503),
            {"sheets": [{"properties": {"title": "Final", "sheetId": 1}}]},
        ])

        with patch("enrichment.sheets_retry.time.sleep") as sleep:
            tabs, error = get_tabs(service, "sheet-id")

        self.assertIsNone(error)
        self.assertEqual(tabs, [{"title": "Final", "sheetId": 1}])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5])

    def test_google_errors_cover_dropped_connections(self):
        self.assertIn(httplib2.ServerNotFoundError, GOOGLE_ERRORS)

        for error in (httplib2.ServerNotFoundError("boom"),
                      http.client.RemoteDisconnected("boom")):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(any(isinstance(error, kind) for kind in GOOGLE_ERRORS))

    def test_every_execute_call_in_sheets_says_if_it_is_safe(self):
        source_path = Path(__file__).resolve().parent.parent / "enrichment" / "sheets.py"
        source = source_path.read_text(encoding="utf-8")
        calls = [line.strip() for line in source.splitlines() if "execute(" in line]

        self.assertTrue(calls)
        for line in calls:
            self.assertIn("repeat_safe=", line)


class TestSheetsModuleUsesRetry(unittest.TestCase):

    def test_every_sheets_call_goes_through_execute(self):
        source_path = Path(__file__).resolve().parent.parent / "enrichment" / "sheets.py"
        source = source_path.read_text(encoding="utf-8")

        self.assertNotIn(".execute()", source)


class TestLeftoverRanges(unittest.TestCase):

    def test_shorter_table_leaves_the_rows_below(self):
        self.assertEqual(leftover_ranges("Output", new_rows=3, new_width=4, old_rows=10, old_width=4),
                         ["'Output'!A4:D10"])

    def test_narrower_table_leaves_the_columns_to_the_right(self):
        self.assertEqual(leftover_ranges("Output", new_rows=5, new_width=2, old_rows=5, old_width=28),
                         ["'Output'!C1:AB5"])

    def test_shorter_and_narrower_table_leaves_both(self):
        self.assertEqual(leftover_ranges("Out put", new_rows=3, new_width=2, old_rows=10, old_width=5),
                         ["'Out put'!A4:E10", "'Out put'!C1:E3"])

    def test_taller_but_narrower_table_clears_columns_only_where_the_old_table_was(self):
        self.assertEqual(leftover_ranges("Output", new_rows=9, new_width=4, old_rows=5, old_width=6),
                         ["'Output'!E1:F5"])

    def test_empty_old_tab_leaves_nothing(self):
        self.assertEqual(leftover_ranges("Output", new_rows=3, new_width=4, old_rows=0, old_width=0), [])

    def test_same_or_larger_table_leaves_nothing(self):
        self.assertEqual(leftover_ranges("Output", new_rows=5, new_width=4, old_rows=5, old_width=4), [])
        self.assertEqual(leftover_ranges("Output", new_rows=9, new_width=6, old_rows=5, old_width=4), [])


class FakeClearRequest:

    def __init__(self, service: "FakeClearService", range_name: str):
        self.service = service
        self.range_name = range_name

    def execute(self) -> dict:
        if self.service.fail:
            raise google_error(400)
        self.service.cleared.append(self.range_name)
        return {}


class FakeClearService:

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.cleared = []

    def spreadsheets(self) -> "FakeClearService":
        return self

    def values(self) -> "FakeClearService":
        return self

    def clear(self, spreadsheetId: str, range: str, body: dict) -> FakeClearRequest:
        return FakeClearRequest(self, range)


class TestClearRange(unittest.TestCase):

    def test_range_is_cleared(self):
        service = FakeClearService()

        cleared, error = clear_range(service, "sheet", "'Output'!A4:D10")

        self.assertIsNone(error)
        self.assertTrue(cleared)
        self.assertEqual(service.cleared, ["'Output'!A4:D10"])

    def test_google_error_is_returned(self):
        cleared, error = clear_range(FakeClearService(fail=True), "sheet", "'Output'!A4:D10")

        self.assertIsNone(cleared)
        self.assertTrue(error.startswith("clear 'Output'!A4:D10: "))
