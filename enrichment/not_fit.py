"""The tab of what did not match: which expert was ruled out for which case, and why. Pure."""

from enrichment.lookup_rules import rule_for_expert

# The words the prompts use for a clear no. Anything else, such as requires_manual_review, stays.
NOT_FIT_VALUES = ("not_fit", "not_qualified", "not_applicable")
NOT_FIT_COLUMNS = [
    "row_index", "result", "case_name", "expert", "why_not", "experts_who_fit", "case_summary",
    "nature_of_suit", "plaintiff_firm", "complaint_link",
]


def verdict_of(output_row: dict, rules: dict) -> str:
    """The expert's own verdict in plain lower case, "" for an expert that gives none."""

    field = rule_for_expert(rules, output_row.get("expert") or "").get("field") or "expert_fit"
    return str(output_row.get(field) or "").strip().lower()


def row_error(output_row: dict) -> str:
    return str(output_row.get("extract_error") or output_row.get("download_error") or "")


def split_not_fit(output_rows: list[dict], rules: dict) -> tuple[list[dict], list[dict]]:
    """(rows to keep, rows of a clear no or a failure). The input is not changed."""

    kept = []
    moved = []
    for output_row in output_rows:
        if row_error(output_row) or verdict_of(output_row, rules) in NOT_FIT_VALUES:
            moved.append(output_row)
        else:
            kept.append(output_row)
    return kept, moved


def case_name_of(output_row: dict) -> str:
    """The case name, also from a prompt that returns it under its own suffixed name."""

    for column in ["case_name_short", *sorted(output_row)]:
        if column.startswith("case_name_short") and output_row.get(column):
            return output_row[column]
    return ""


def not_fit_table(output_rows: list[dict], rules: dict, names: dict,
                  case_names: dict) -> tuple[list[str], list[list]]:
    """One row per case and expert ruled out, with the reason and who does fit the case.

    names gives a prompt key the expert's name, case_names a row_index the sheet's case name. Cases
    nobody fits come first.
    """

    kept, moved = split_not_fit(output_rows, rules)
    fits = {}
    for output_row in kept:
        expert = output_row.get("expert") or ""
        if not expert:
            continue
        strength = verdict_of(output_row, rules) or str(output_row.get("match_fit") or "")
        label = names.get(expert, expert)
        if strength:
            label += f" ({strength.removesuffix('_fit').replace('_', ' ')})"
        known = fits.setdefault(output_row["row_index"], [])
        if label not in known:
            known.append(label)

    rows = []
    seen = set()
    for output_row in moved:
        row_index = output_row["row_index"]
        expert = output_row.get("expert") or ""
        if (row_index, expert) in seen:
            continue
        seen.add((row_index, expert))
        error = row_error(output_row)
        rows.append([
            row_index,
            "could not be read" if error else "not a fit",
            case_name_of(output_row) or case_names.get(row_index) or "",
            names.get(expert, expert),
            error or output_row.get("fit_reason") or "",
            ", ".join(fits.get(row_index, [])) or "nobody",
            output_row.get("reader_summary") or output_row.get("summary") or "",
            output_row.get("nature_of_suit") or "",
            output_row.get("plaintiff_firm") or "",
            output_row.get("pdf_url") or "",
        ])
    rows.sort(key=lambda row: (row[0] in fits, row[0], row[3]))
    return NOT_FIT_COLUMNS, rows
