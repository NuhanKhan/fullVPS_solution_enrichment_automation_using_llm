"""Which complaints another tab of the same file already holds a usable result for.

A result row is usable when neither error column says the row failed, and when the fit column the
expert's prompt asks for, if the tab has one, is not blank. One usable row is enough for the whole
complaint: the output has one row per attorney, and any of them proves the complaint was read.
"""

from googleapiclient.discovery import Resource

from enrichment.sheets import get_sheet_values, quote_tab

LINK_COLUMN = "complaint_cell_value"
DOWNLOAD_ERROR_COLUMN = "download_error"
EXTRACT_ERROR_COLUMN = "extract_error"


def clean_header(name: object) -> str:
    """A header cell without a byte order mark or spaces around it."""

    return str(name).replace("\ufeff", "").strip()


def cell(row: list, index: int | None) -> str:
    """The value of a column of a result row, "" when the column is missing or the cell is empty."""

    if index is None or index >= len(row) or row[index] is None:
        return ""
    return str(row[index]).strip()


def column_index(header: list[str], name: str) -> int | None:
    if name in header:
        return header.index(name)
    return None


def done_links(values: list[list], fit_field: str | None) -> tuple[set[str] | None, str | None]:
    """The links of the complaints a done tab holds a usable result for, from its raw values.

    fit_field is the label the expert prompt asks for, or None when it asks for none. A tab without
    that column cannot check it, so it is not checked. A blank link is not a result for anything.
    """

    if not values or not values[0]:
        return (None, "the tab is empty")

    header = []
    for name in values[0]:
        header.append(clean_header(name))

    link_at = column_index(header, LINK_COLUMN)
    if link_at is None:
        return (None, f"the tab has no {LINK_COLUMN!r} column")
    if len(values) <= 1:
        return (None, "the tab holds only a header row")

    download_at = column_index(header, DOWNLOAD_ERROR_COLUMN)
    extract_at = column_index(header, EXTRACT_ERROR_COLUMN)
    fit_at = column_index(header, fit_field) if fit_field else None

    links = set()
    for row in values[1:]:
        link = cell(row, link_at)
        if not link:
            continue
        if cell(row, download_at) or cell(row, extract_at):
            continue
        if fit_at is not None and not cell(row, fit_at):
            continue
        links.add(link)
    return (links, None)


def read_done_links(service: Resource, sheet_id: str, input_tab: str, done_tabs: list[str],
                    titles: list[str], fit_field: str | None
                    ) -> tuple[set[str] | None, list[str] | None, str | None]:
    """Read every done tab once and join their usable links.

    Every tab is checked before the input tab is read again: an unknown name, the input tab itself
    and a tab with no result rows are most likely a mistake, and a run must stop before any job is
    created from the wrong tab.
    """

    links = set()
    used = []
    for tab in dict.fromkeys(done_tabs):
        if tab == input_tab:
            return (None, None, f"done: {tab!r} is the input tab, name a tab that holds results")
        if tab not in titles:
            return (None, None, f"done: tab {tab!r} is not in the file, the file has: {', '.join(titles)}")
        values, error = get_sheet_values(service, sheet_id, quote_tab(tab))
        if error:
            return (None, None, f"done: cannot read tab {tab!r}: {error}")
        tab_links, error = done_links(values, fit_field)
        if error:
            return (None, None, f"done: tab {tab!r}: {error}")
        links |= tab_links
        used.append(tab)
    return (links, used, None)
