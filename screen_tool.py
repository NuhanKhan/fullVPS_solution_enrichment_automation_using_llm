"""Entry point: find out which kinds of experts are worth looking for, from a category sheet's rows.

screen_tool.py run     screens a mixed pilot of rows (paid unless --dry-run) into the database
screen_tool.py export  writes the stored results to two tabs of the same sheet (three with --experts) and to CSV files
"""

import argparse
import logging
import math
import sys

from enrichment.budget import check_month
from enrichment.config import (
    OUTPUT_DIR,
    SCREENING_CASE_TAB,
    SCREENING_MISSING_TAB,
    SCREENING_SHORTLIST_TAB,
    SPECIALTY_GROUPS_PATH,
)
from enrichment.db import get_db_pool
from enrichment.export import save_csv, table_to_csv
from enrichment.llm import get_openrouter_client
from enrichment.screening import row_error
from enrichment.screening_report import (
    CASE_COLUMNS,
    EXPERT_CASE_COLUMNS,
    EXPERT_SHORTLIST_COLUMNS,
    MISSING_COLUMNS,
    SHORTLIST_COLUMNS,
    case_rows,
    decision_counts,
    load_groups,
    missing_rows,
    shortlist_rows,
)
from enrichment.screening_run import (
    load_screening_prompts,
    plan_screening,
    run_screening,
)
from enrichment.screening_sample import (
    KINDS,
    all_rows,
    kind_counts,
    pick_sample,
    results_of_tab,
)
from enrichment.screening_staff import load_staff
from enrichment.screening_store import load_screenings
from enrichment.sheet_link import parse_sheet_link, pick_input_tab
from enrichment.sheets import (
    clear_range,
    dicts_to_rows,
    get_service,
    get_sheet_values,
    get_tabs,
    leftover_ranges,
    quote_tab,
    rows_to_dicts,
    write_table,
)

PER_KIND = 16


def dollars(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a dollar amount above zero")
    return value


def kind_list(text: str) -> tuple:
    kinds = tuple(part.strip() for part in text.split(","))
    for kind in kinds:
        if kind not in KINDS:
            raise argparse.ArgumentTypeError(f"{kind!r} is not one of {', '.join(KINDS)}")
    return kinds


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Screen sheet rows for kinds of experts worth looking for.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="screen a mixed pilot of rows, or every row with --all")
    run.add_argument("--all", action="store_true", help="every row of the tab, not a sample")
    run.add_argument("--per-kind", type=int, default=None, help=f"rows of each kind (default {PER_KIND})")
    run.add_argument("--kinds", type=kind_list, default=None, help="only these kinds, comma separated")
    run.add_argument("--seed", type=int, default=1)
    run.add_argument("--max-cost", type=dollars, default=None)
    run.add_argument("--workers", type=int, default=5)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--retry-held", action="store_true", help="ask again the rows whose answer was held as malformed")

    export = commands.add_parser("export", help="write the stored results to the sheet")
    export.add_argument("--case-tab", default=SCREENING_CASE_TAB)
    export.add_argument("--shortlist-tab", default=SCREENING_SHORTLIST_TAB)
    export.add_argument("--missing-tab", default=SCREENING_MISSING_TAB,
                        help="with --experts: the tab for PRIORITY cases none of our experts covers")
    export.add_argument("--replace", action="store_true", help="write over tabs that already hold data")
    export.add_argument("--experts", action="store_true",
                        help="name our experts for PRIORITY cases, or the specialty to recruit for")

    for command in (run, export):
        command.add_argument("--link", required=True, help="the Google Sheets link")
        command.add_argument("--input-tab", default=None)
        command.add_argument("--category", required=True, help="the name of a file in prompts/screening")

    args = parser.parse_args()
    if args.command == "run" and not args.dry_run and args.max_cost is None:
        parser.error("run makes paid calls: give --max-cost, or --dry-run")
    if args.command == "run":
        if args.all and (args.per_kind is not None or args.kinds is not None):
            parser.error("--all screens every row: it takes no --per-kind or --kinds")
        args.per_kind = PER_KIND if args.per_kind is None else args.per_kind
        args.kinds = KINDS if args.kinds is None else args.kinds
    return args


def failed(error: str) -> int:
    logging.error(error)
    return 1


def open_tab(service: object, args: argparse.Namespace) -> tuple[str | None, list[str], str | None, str | None]:
    """Returns (sheet id, tab titles, input tab, error)."""

    link, error = parse_sheet_link(args.link)
    if error:
        return None, [], None, error
    tabs, error = get_tabs(service, link["sheet_id"])
    if error:
        return None, [], None, f"read: {error}"
    tab, error = pick_input_tab(tabs, link["gid"], args.input_tab)
    return link["sheet_id"], [item["title"] for item in tabs], tab, error


def read_rows(service: object, sheet_id: str, tab: str) -> tuple[list[dict] | None, str | None]:
    values, error = get_sheet_values(service, sheet_id, quote_tab(tab))
    if error:
        return None, f"read: {error}"
    rows, error = rows_to_dicts(values)
    if error:
        return None, f"read: {error}"
    return rows, None


def run_command(args: argparse.Namespace) -> int:
    prompts, error = load_screening_prompts(args.category)
    if error:
        return failed(error)

    service = get_service()
    sheet_id, _titles, tab, error = open_tab(service, args)
    if error:
        return failed(error)
    rows, error = read_rows(service, sheet_id, tab)
    if error:
        return failed(error)
    if not rows:
        return failed("read: the tab has no rows")
    error = row_error(rows[0])
    if error:
        return failed(error)

    if args.all:
        sample = all_rows(rows)
        logging.info(f"{len(rows)} rows in the tab, {len(sample)} with a radar link to screen")
    else:
        sample = pick_sample(rows, args.per_kind, args.seed, args.kinds)
        logging.info(f"{len(rows)} rows in the tab, {len(sample)} in the pilot: {kind_counts(sample)}")

    pool = get_db_pool()
    try:
        _month, error = check_month(pool, expire_holds=not args.dry_run)
        if error:
            if not args.dry_run:
                return failed(error)
            logging.warning(f"a real run would stop here: {error}")

        plan, error = plan_screening(pool, args.category, prompts["version"], sample, retry_held=args.retry_held)
        if error:
            return failed(error)
        logging.info(f"plan for prompt {prompts['version']}: {plan['rows']} rows, {plan['stored']} already "
                     f"screened (free), {plan['to_ask']} to ask, estimate ${plan['estimate']:.2f}")
        if args.dry_run:
            return 0

        stats, error = run_screening(pool, get_openrouter_client(), prompts, args.category, sample,
                                     args.workers, args.max_cost, retry_held=args.retry_held)
    finally:
        pool.close()
    if error:
        return failed(error)
    logging.info(f"screening done: {stats['asked']} asked, {stats['stored']} already stored, {stats['held']} held "
                 f"for review, {stats['failures']} failed, cost ${stats['cost']:.4f}")
    if stats["stopped_early"]:
        logging.warning(f"stopped early by {stats['stopped_by']}; run the same command again to continue")
    return 0


def export_command(args: argparse.Namespace) -> int:
    prompts, error = load_screening_prompts(args.category)
    if error:
        return failed(error)
    groups, error = load_groups(SPECIALTY_GROUPS_PATH, args.category)
    if error:
        return failed(error)

    staff = None
    pool = get_db_pool()
    try:
        entries, error = load_screenings(pool, args.category)
        if not error and args.experts:
            staff, error = load_staff(pool, groups)
    finally:
        pool.close()
    if error:
        return failed(error)
    current = [entry for entry in entries if entry["version"] == prompts["version"]]
    if len(current) < len(entries):
        logging.warning(f"{len(entries) - len(current)} results of an older prompt are left out")

    service = get_service()
    sheet_id, titles, input_tab, error = open_tab(service, args)
    if error:
        return failed(error)
    rows, error = read_rows(service, sheet_id, input_tab)
    if error:
        return failed(error)
    current = results_of_tab(current, rows)
    if not current:
        return failed("export: no results for this tab, category and prompt")
    logging.info(f"{len(current)} results for the {len(rows)} rows of tab {input_tab!r}")

    tables = [
        (args.case_tab, "cases", CASE_COLUMNS if staff is None else EXPERT_CASE_COLUMNS,
         case_rows(current, staff)),
        (args.shortlist_tab, "shortlist", SHORTLIST_COLUMNS if staff is None else EXPERT_SHORTLIST_COLUMNS,
         shortlist_rows(current, groups, staff)),
    ]
    if staff is not None:
        tables.append((args.missing_tab, "missing", MISSING_COLUMNS, missing_rows(current, staff)))
    tabs = [table[0] for table in tables]
    if len(set(tabs)) < len(tabs) or input_tab in tabs:
        return failed("export: the input tab and the result tabs must all differ")

    # Look at every tab before writing either, so a refusal leaves the sheet as it was
    old_tables = {}
    for tab, _name, _columns, _rows in tables:
        if tab not in titles:
            continue
        values, error = get_sheet_values(service, sheet_id, quote_tab(tab))
        if error:
            return failed(f"read: {error}")
        if values and not args.replace:
            return failed(f"export: tab {tab!r} already holds data, give --replace to write over it")
        old_tables[tab] = values

    for tab, name, columns, dicts in tables:
        rows = dicts_to_rows(dicts, columns)
        _path, error = save_csv(f"{OUTPUT_DIR}/screening_{args.category}_{name}.csv", table_to_csv(columns, rows))
        if error:
            return failed(error)
        _cells, error = write_table(service, sheet_id, tab, columns, rows)
        if error:
            return failed(error)
        old = old_tables.get(tab) or []
        old_width = max((len(row) for row in old), default=0)
        for leftover in leftover_ranges(tab, len(rows) + 1, len(columns), len(old), old_width):
            _cleared, error = clear_range(service, sheet_id, leftover)
            if error:
                return failed(f"export: {error}")
        logging.info(f"{len(rows)} rows written to tab {tab!r}")

    logging.info(f"decisions: {decision_counts(current)}")
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    args = parse_args()
    if args.command == "run":
        return run_command(args)
    return export_command(args)


if __name__ == "__main__":
    sys.exit(main())
