import unittest
from unittest.mock import patch

from googleapiclient.errors import HttpError

from enrichment.sheets import (
    chunk_rows,
    column_letter,
    dicts_to_rows,
    get_sheet_links,
    merge_header,
    quote_tab,
    rows_to_dicts,
    update_cell,
    update_row,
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
            sheets.append({"properties": {"title": title, "sheetId": index}})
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

    def test_write_table_quotes_a_tab_name_with_spaces(self):
        service = FakeService(tabs=["Output run 12"])

        write_table(service, "sheet-id", "Output run 12", TABLE_HEADER, TABLE_ROWS)

        self.assertEqual(service.calls[0]["range"], "'Output run 12'!A1")

    def test_write_table_returns_export_error_on_http_error(self):
        service = FakeService(tabs=["Final"], error=http_error())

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

    def __init__(self, row_data: list | None = None, error: Exception | None = None):
        self.row_data = row_data or []
        self.error = error

    def get(self, spreadsheetId: str, ranges: list[str], includeGridData: bool,
            fields: str) -> FakeRequest:
        if self.error:
            raise self.error
        return FakeRequest({"sheets": [{"data": [{"rowData": self.row_data}]}]})


class FakeGridService:

    def __init__(self, row_data: list | None = None, error: Exception | None = None):
        self.row_data = row_data
        self.error = error

    def spreadsheets(self) -> FakeGridSpreadsheets:
        return FakeGridSpreadsheets(self.row_data, self.error)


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
        service = FakeGridService(error=http_error())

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
        service = FakeService(tabs=["Week"], error=http_error())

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
