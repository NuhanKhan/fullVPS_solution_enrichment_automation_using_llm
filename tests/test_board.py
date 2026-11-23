import unittest

from enrichment import board

HEADERS = ["EXPERT", "FILE", "STATUS", "Deadline"]

LABEL = "Dr. Kathryn Maxwell - Family Medicine Telemedicine Urgent Care"
PROMPT_KEY = "katie_maxwell_family_medicine"
OTHER_LABEL = "Dr. Sam Morhaim - Dental"
OTHER_KEY = "sam_morhaim_periodontics"

EXPERT_MAP = {LABEL: PROMPT_KEY, OTHER_LABEL: OTHER_KEY}
PROMPT_KEYS = {PROMPT_KEY, OTHER_KEY}

LINK_ONE = "https://docs.google.com/spreadsheets/d/one/edit#gid=0"
LINK_TWO = "https://docs.google.com/spreadsheets/d/two/edit#gid=0"

SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_abcde"


def values(*rows: list) -> list[list]:
    return [list(HEADERS)] + [list(row) for row in rows]


def links(*hyperlinks: str) -> list[list]:
    grid = [["", "", "", ""]]
    for hyperlink in hyperlinks:
        grid.append(["", hyperlink, "", ""])
    return grid


def parse(rows: list[list], hyperlinks: list[list] | None = None,
          expert_map: dict | None = None, prompt_keys: set | None = None):
    return board.parse_board(
        values(*rows),
        hyperlinks if hyperlinks is not None else links(*[""] * len(rows)),
        EXPERT_MAP if expert_map is None else expert_map,
        PROMPT_KEYS if prompt_keys is None else prompt_keys,
    )


class TestParseBoard(unittest.TestCase):

    def test_reads_expert_file_link_and_status_per_row(self):
        result, error = parse(
            [[LABEL, "Open file", "NOT STARTED", "2026-11-20"],
             [OTHER_LABEL, "Open file", "DONE", "2026-11-20"]],
            links(LINK_ONE, LINK_TWO),
        )

        self.assertIsNone(error)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["row_index"], 2)
        self.assertEqual(result[0]["label"], LABEL)
        self.assertEqual(result[0]["file_link"], LINK_ONE)
        self.assertEqual(result[0]["status"], "NOT STARTED")
        self.assertEqual(result[0]["prompt_key"], PROMPT_KEY)
        self.assertIsNone(result[0]["skip_reason"])
        self.assertEqual(result[1]["row_index"], 3)
        self.assertEqual(result[1]["file_link"], LINK_TWO)
        self.assertEqual(result[1]["status"], "DONE")

    def test_only_not_started_rows_are_runnable_case_and_spaces_ignored(self):
        result, error = parse(
            [[LABEL, "Open file", "  not started  ", ""],
             [OTHER_LABEL, "Open file", "Not Started", ""]],
            links(LINK_ONE, LINK_TWO),
        )

        self.assertIsNone(error)
        self.assertEqual([row["skip_reason"] for row in result], [None, None])
        self.assertEqual([row["prompt_key"] for row in result], [PROMPT_KEY, OTHER_KEY])

    def test_rows_with_other_statuses_are_left_alone(self):
        statuses = ["IN PROGRESS", "DONE", "Uploaded", "HOLD", ""]
        rows = [[LABEL, "Open file", status, ""] for status in statuses]

        result, error = parse(rows, links(*[LINK_ONE] * len(rows)))

        self.assertIsNone(error)
        for row in result:
            self.assertIsNotNone(row["skip_reason"])
            self.assertIsNone(row["prompt_key"])
        self.assertIn("status", result[0]["skip_reason"])
        self.assertIn("status", result[4]["skip_reason"])
        self.assertIn("status", result[4]["skip_reason"])

    def test_row_without_a_spreadsheet_link_is_skipped_with_reason(self):
        result, error = parse(
            [[LABEL, "Open file", "NOT STARTED", ""],
             [OTHER_LABEL, "Open file", "NOT STARTED", ""]],
            links("", "https://docs.google.com/document/d/abc/edit"),
        )

        self.assertIsNone(error)
        self.assertIn("link", result[0]["skip_reason"])
        self.assertIn("link", result[1]["skip_reason"])
        self.assertEqual([row["skip_reason"] is None for row in result], [False, False])

    def test_label_missing_from_the_map_is_skipped_with_reason(self):
        result, error = parse(
            [["Doug Seeman - Entomology", "Open file", "NOT STARTED", ""]],
            links(LINK_ONE),
        )

        self.assertIsNone(error)
        self.assertEqual(result[0]["prompt_key"], None)
        self.assertIn("no prompt for", result[0]["skip_reason"])
        self.assertIn("Doug Seeman - Entomology", result[0]["skip_reason"])

    def test_map_entry_pointing_to_a_missing_prompt_file_is_skipped_with_reason(self):
        result, error = parse(
            [[LABEL, "Open file", "NOT STARTED", ""]],
            links(LINK_ONE),
            expert_map={LABEL: "gone_prompt"},
        )

        self.assertIsNone(error)
        self.assertEqual(result[0]["prompt_key"], None)
        self.assertIn("no prompt file for", result[0]["skip_reason"])
        self.assertIn("gone_prompt", result[0]["skip_reason"])

    def test_label_with_spaces_around_it_still_finds_the_map_entry(self):
        result, error = parse(
            [[f"  {LABEL}  ", "Open file", "NOT STARTED", ""]],
            links(LINK_ONE),
        )

        self.assertIsNone(error)
        self.assertEqual(result[0]["prompt_key"], PROMPT_KEY)
        self.assertEqual(result[0]["label"], LABEL)

    def test_missing_columns_are_an_error(self):
        for missing in ("EXPERT", "FILE", "STATUS"):
            headers = [header for header in HEADERS if header != missing]
            values_without = [headers] + [["", "", ""]]
            result, error = board.parse_board(values_without, [[""], [""]], EXPERT_MAP, PROMPT_KEYS)
            self.assertIsNone(result)
            self.assertIn(missing, error)

    def test_empty_tab_is_an_error(self):
        result, error = board.parse_board([], [], EXPERT_MAP, PROMPT_KEYS)
        self.assertIsNone(result)
        self.assertIn("header", error)


def file_row(row_index: int, skip_reason: str | None = None) -> dict:
    prompt_key = PROMPT_KEY
    if skip_reason:
        prompt_key = None
    return {"row_index": row_index, "label": LABEL, "file_link": LINK_ONE, "status": "",
            "prompt_key": prompt_key, "skip_reason": skip_reason}


class TestParseRows(unittest.TestCase):

    def test_single_row(self):
        rows, error = board.parse_rows("14")

        self.assertIsNone(error)
        self.assertEqual(rows, [14])

    def test_list_with_spaces(self):
        rows, error = board.parse_rows(" 14 , 16 ,33 ")

        self.assertIsNone(error)
        self.assertEqual(rows, [14, 16, 33])

    def test_range(self):
        rows, error = board.parse_rows("2-5")

        self.assertIsNone(error)
        self.assertEqual(rows, [2, 3, 4, 5])

    def test_mixed_list_is_sorted_without_duplicates(self):
        rows, error = board.parse_rows("9, 2-3, 5, 2, 4")

        self.assertIsNone(error)
        self.assertEqual(rows, [2, 3, 4, 5, 9])

    def test_header_row_and_below_is_an_error(self):
        for text in ("1", "1-3", "0"):
            rows, error = board.parse_rows(text)
            self.assertIsNone(rows)
            self.assertTrue(error.startswith("board: --rows"), error)
            self.assertIn("below", error)
            self.assertIn(text, error)

    def test_text_backward_range_and_empty_are_errors_naming_the_part(self):
        cases = [("abc", "abc"), ("9-5", "9-5"), ("", "empty"), ("   ", "empty")]
        for text, part in cases:
            rows, error = board.parse_rows(text)
            self.assertIsNone(rows)
            self.assertTrue(error.startswith("board: --rows"), error)
            self.assertIn(part, error)


class TestChooseRows(unittest.TestCase):

    def test_no_choice_keeps_every_runnable_row(self):
        rows = [file_row(2), file_row(3, "status is 'DONE'"), file_row(4)]

        chosen, error = board.choose_rows(rows, None)

        self.assertIsNone(error)
        self.assertEqual([row["row_index"] for row in chosen], [2, 4])

    def test_only_chosen_rows_are_returned_in_board_order(self):
        rows = [file_row(2), file_row(3), file_row(4)]

        chosen, error = board.choose_rows(rows, [4, 2])

        self.assertIsNone(error)
        self.assertEqual([row["row_index"] for row in chosen], [2, 4])

    def test_one_row_that_cannot_run_is_an_error(self):
        rows = [file_row(2), file_row(3, "status is 'DONE'")]

        chosen, error = board.choose_rows(rows, [3])

        self.assertIsNone(chosen)
        self.assertTrue(error.startswith("board: --rows"), error)
        self.assertIn("row 3: status is 'DONE'", error)

    def test_error_names_every_bad_row_with_its_reason(self):
        rows = [file_row(2), file_row(3, "status is 'DONE'"),
                file_row(4, "no prompt for 'Unknown Expert'"), file_row(6)]

        chosen, error = board.choose_rows(rows, [2, 3, 4, 99])

        self.assertIsNone(chosen)
        self.assertIn("row 3: status is 'DONE'", error)
        self.assertIn("row 4: no prompt for 'Unknown Expert'", error)
        self.assertIn("row 99: not on the board", error)

    def test_row_not_on_the_board_is_an_error(self):
        rows = [file_row(2)]

        chosen, error = board.choose_rows(rows, [99])

        self.assertIsNone(chosen)
        self.assertIn("row 99: not on the board", error)


class TestIsResultHeader(unittest.TestCase):

    def test_result_header_needs_both_columns(self):
        self.assertTrue(board.is_result_header(["pdf_url", "expert_fit"]))
        self.assertTrue(board.is_result_header(["case", "expert_fit", "pdf_url"]))
        self.assertFalse(board.is_result_header(["pdf_url", "case"]))
        self.assertFalse(board.is_result_header(["expert_fit", "case"]))
        self.assertFalse(board.is_result_header([]))

    def test_result_header_survives_a_bom_and_spaces(self):
        self.assertTrue(board.is_result_header(["\ufeffpdf_url ", " expert_fit "]))


class TestParseExpertMap(unittest.TestCase):

    def test_reads_label_to_prompt_key(self):
        text = "board_label,prompt_key\n" + LABEL + "," + PROMPT_KEY + "\n" + OTHER_LABEL + "," + OTHER_KEY + "\n"

        result, error = board.parse_expert_map(text)

        self.assertIsNone(error)
        self.assertEqual(result, EXPERT_MAP)

    def test_blank_lines_and_spaces_are_ignored(self):
        text = f" board_label , prompt_key \n\n  {LABEL} , {PROMPT_KEY}  \n"

        result, error = board.parse_expert_map(text)

        self.assertIsNone(error)
        self.assertEqual(result, {LABEL: PROMPT_KEY})

    def test_missing_prompt_key_column_is_an_error(self):
        result, error = board.parse_expert_map("board_label,other\n")

        self.assertIsNone(result)
        self.assertIn("prompt_key", error)

    def test_missing_board_label_column_is_an_error(self):
        result, error = board.parse_expert_map("other,prompt_key\n")

        self.assertIsNone(result)
        self.assertIn("board_label", error)

    def test_empty_map_text_is_an_error(self):
        result, error = board.parse_expert_map("")
        self.assertIsNone(result)
        self.assertIsNotNone(error)


class TestBoardHeaders(unittest.TestCase):

    def test_progress_and_output_columns_are_added_after_the_last_header_once(self):
        headers = ["EXPERT", "FILE", "STATUS", "Deadline"]

        once = board.header_with_board_columns(headers)

        self.assertEqual(once, headers + ["Progress", "Output"])
        self.assertEqual(board.header_with_board_columns(once), once)

    def test_existing_progress_column_keeps_its_place(self):
        headers = ["EXPERT", "FILE", "STATUS", "Progress", "Deadline"]

        result = board.header_with_board_columns(headers)

        self.assertEqual(result, ["EXPERT", "FILE", "STATUS", "Progress", "Deadline", "Output"])

    def test_header_lookup_ignores_case_and_spaces(self):
        self.assertEqual(board.header_index([" expert ", "FILE"], "EXPERT"), 0)
        self.assertIsNone(board.header_index(["EXPERT"], "STATUS"))


class TestProgressText(unittest.TestCase):

    def test_progress_text_formats(self):
        self.assertEqual(board.progress_starting(), "starting")
        self.assertEqual(board.progress_running(7, 0, 312), "run 7: 0/312")
        self.assertEqual(board.progress_running(7, 25, 312), "run 7: 25/312")
        self.assertEqual(board.progress_done(7, 312, 3.26), "run 7: 312 rows, $3.26")
        self.assertEqual(
            board.progress_stopped(7, 25, 312),
            "stopped at cost limit, run 7: 25/312, resume with --resume 7",
        )
        self.assertEqual(
            board.progress_error("board: open file: 404", 7),
            "board: open file: 404; resume with --resume 7 or --export 7",
        )
        self.assertEqual(board.progress_error("board: open file: 404", None), "board: open file: 404")
        self.assertEqual(
            board.progress_prompt_changed(8),
            "8 rows were scored with an older prompt; run the board with --redo-changed (paid) "
            "or --keep-old (free)",
        )


class TestOutput(unittest.TestCase):

    def test_output_link_points_to_the_tab_gid(self):
        self.assertEqual(
            board.output_link(SHEET_ID, 9315286),
            f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit#gid=9315286",
        )

    def test_output_tab_name_falls_back_to_output_run_id_when_output_exists(self):
        self.assertEqual(board.output_tab_name(["Final"], False, 7), "Output")
        self.assertEqual(board.output_tab_name(["Final", "Output"], False, 7), "Output")
        self.assertEqual(board.output_tab_name(["Final", "Output"], True, 7), "Output run 7")


class TestTabHasContent(unittest.TestCase):

    def test_a_blank_tab_has_no_content(self):
        self.assertFalse(board.tab_has_content([]))
        self.assertFalse(board.tab_has_content([[""]]))

    def test_any_filled_cell_counts_as_content(self):
        self.assertTrue(board.tab_has_content([[""], ["row_index"]]))


class TestPlanLine(unittest.TestCase):

    def test_plan_line_names_the_row_prompt_rows_and_cost(self):
        file_row = {"row_index": 12, "label": "Dr. Kathryn Maxwell", "prompt_key": PROMPT_KEY}
        counts = {"new": 272, "cached": 40, "prompt changed": 0, "lookup owed": 0}

        line = board.format_plan(file_row, counts, 3.26)

        self.assertEqual(
            line,
            f"row 12: Dr. Kathryn Maxwell -> {PROMPT_KEY}, 312 rows, 40 cached, 0 prompt changed, "
            "272 new, about $3.26",
        )

    def test_plan_line_shows_prompt_changed_rows(self):
        file_row = {"row_index": 12, "label": "Dr. Kathryn Maxwell", "prompt_key": PROMPT_KEY}
        counts = {"new": 0, "cached": 304, "prompt changed": 8, "lookup owed": 0}

        line = board.format_plan(file_row, counts, 0.1)

        self.assertIn("312 rows, 304 cached, 8 prompt changed", line)
