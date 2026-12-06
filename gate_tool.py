"""Entry point: gate_tool.py check (--run N | --runs LIST) [--at TIME].

Reads one finished run, or a batch of them as one list, and the copied mailing history, and writes
a local CSV saying who may be emailed and why. It never sends anything and never changes a
database row.
"""

import argparse
import csv
import logging
import os
import sys

from enrichment.config import (
    CAMPAIGN_EXPERTS_PATH,
    EMAIL_LOOKUP_RULES_PATH,
    GATE_BATCH_REPORT_PATTERN,
    GATE_HISTORY_MAX_AGE_HOURS,
    GATE_MAX_RUNS,
    GATE_REPORT_PATTERN,
)
from enrichment.db import get_db_pool
from enrichment.gate_store import (
    check_runs,
    database_clock,
    load_campaign_experts,
)
from enrichment.gatekeeper import REPORT_FIELDS, as_datetime
from enrichment.lookup_rules import load_lookup_rules
from enrichment.run_lock import acquire_run_locks, release_run_lock

REASON_ORDER = (
    "no email",
    "bad email",
    "no fit",
    "bounced",
    "unsubscribed",
    "blocked",
    "do not contact",
    "wrong person",
    "pro se",
    "not interested",
    "already emailed about this case",
    "older case",
    "better case in this list",
    "may be emailed",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Say who may be emailed for a finished run or a batch. It writes a CSV and "
                    "sends nothing."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check one finished run or a batch of them")
    runs = check.add_mutually_exclusive_group(required=True)
    runs.add_argument("--run", type=int, help="the finished run id")
    runs.add_argument("--runs", help="finished run ids, comma separated and with ranges: 121-168")
    check.add_argument("--at", default=None,
                       help="the check time (ISO 8601, UTC when no zone is given); "
                            "default: the database clock")
    return parser.parse_args()


def parse_run_list(text: str | None) -> tuple[list[int] | None, str | None]:
    """A batch of run ids from comma separated ids and inclusive ranges, sorted and unique."""

    if text is None or not text.strip():
        return None, "gate: --runs is empty"
    ids = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            return None, "gate: --runs has an empty value"
        if part.startswith("-"):
            return None, f"gate: --runs ids must be positive: {part}"
        if "-" in part:
            start_text, _, end_text = part.partition("-")
            start = _run_number(start_text)
            end = _run_number(end_text)
            if start is None or end is None:
                return None, f"gate: --runs has a value that is not a number: {part}"
            if start <= 0 or end <= 0:
                return None, f"gate: --runs ids must be positive: {part}"
            if end < start:
                return None, f"gate: --runs range {part} ends before it starts"
            ids.update(range(start, end + 1))
        else:
            number = _run_number(part)
            if number is None:
                return None, f"gate: --runs has a value that is not a number: {part}"
            if number <= 0:
                return None, f"gate: --runs ids must be positive: {part}"
            ids.add(number)
    if len(ids) > GATE_MAX_RUNS:
        return None, f"gate: --runs has more than {GATE_MAX_RUNS} runs"
    return sorted(ids), None


def _run_number(text: str) -> int | None:
    try:
        return int(text.strip())
    except ValueError:
        return None


def check_time_from(at_text: str | None, pool) -> tuple[object | None, str | None]:
    if at_text is None:
        return database_clock(pool)
    moment = as_datetime(at_text)
    if moment is None:
        return None, "gate: --at is not a time"
    return moment, None


def reason_order(reason: str) -> tuple:
    """A stable order for the log: the rules in order, the days reason in its place."""

    if reason.startswith("emailed ") and reason.endswith(" days ago"):
        return (REASON_ORDER.index("already emailed about this case"), reason)
    if reason in REASON_ORDER:
        return (REASON_ORDER.index(reason), "")
    return (len(REASON_ORDER), reason)


def write_rows(path: str, rows: list[dict]) -> tuple[int | None, str | None]:
    folder = os.path.dirname(path)
    try:
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(REPORT_FIELDS),
                                    extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({field: ("" if row.get(field) is None else row.get(field))
                                 for field in REPORT_FIELDS})
    except OSError as exc:
        return None, f"gate: write {path}: {type(exc).__name__}"
    return len(rows), None


def write_report(run_id: int, rows: list[dict]) -> tuple[int | None, str | None]:
    return write_rows(GATE_REPORT_PATTERN.format(run_id=run_id), rows)


def write_batch_report(first: int, last: int, rows: list[dict]) -> tuple[int | None, str | None]:
    return write_rows(GATE_BATCH_REPORT_PATTERN.format(first=first, last=last), rows)


def log_counts(rows: list[dict]) -> None:
    counts = {}
    for row in rows:
        counts[row["reason"]] = counts.get(row["reason"], 0) + 1
    for reason in sorted(counts, key=reason_order):
        logging.info(f"gate: {reason}: {counts[reason]}")


def log_retainer_counts(rows: list[dict]) -> None:
    emailed = [row for row in rows if row["reason"] == "may be emailed"]
    yes = len([row for row in emailed if row["retainer"] == "yes"])
    no = len([row for row in emailed if row["retainer"] == "no"])
    unknown = len([row for row in emailed if row["retainer"] == "unknown"])
    logging.info(f"gate: retainer yes: {yes}, no: {no}, unknown: {unknown}")


def run_check(pool, run_id: int | None = None, at_text: str | None = None,
              runs_text: str | None = None) -> int:
    rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
    if error:
        logging.error(f"gate: {error}")
        return 1
    campaign_experts, error = load_campaign_experts(CAMPAIGN_EXPERTS_PATH)
    if error:
        logging.error(error)
        return 1

    if runs_text is not None:
        run_ids, error = parse_run_list(runs_text)
        if error:
            logging.error(error)
            return 1
    elif run_id is not None:
        run_ids = [run_id]
    else:
        logging.error("gate: give --run or --runs")
        return 1

    check_time, error = check_time_from(at_text, pool)
    if error:
        logging.error(error)
        return 1

    lock, error = acquire_run_locks(pool.conninfo, run_ids)
    if error:
        if error.startswith("db:"):
            logging.error("gate: could not lock the runs")
        else:
            logging.error(f"gate: {error.split(': ', 1)[1]}")
        return 1
    try:
        return write_checked_report(pool, run_ids, check_time, rules, campaign_experts)
    finally:
        release_run_lock(lock)


def write_checked_report(pool, run_ids: list[int], check_time, rules: dict,
                         campaign_experts: dict) -> int:
    """Read and write the report while the run locks protect it from retention."""

    report, error = check_runs(pool, run_ids, check_time, rules, campaign_experts)
    if error:
        logging.error(error)
        return 1

    age = report["copy_age_hours"]
    if age is not None and age > GATE_HISTORY_MAX_AGE_HOURS:
        logging.warning(f"gate: the mailing history was copied {age:.0f} hours ago, older than "
                        f"{GATE_HISTORY_MAX_AGE_HOURS} hours: this answer may be out of date")

    rows = report["rows"]
    if len(run_ids) == 1:
        written, error = write_report(run_ids[0], rows)
        path = GATE_REPORT_PATTERN.format(run_id=run_ids[0])
        heading = f"gate: run {run_ids[0]}: {written} attorney rows, "
    else:
        first, last = run_ids[0], run_ids[-1]
        written, error = write_batch_report(first, last, rows)
        path = GATE_BATCH_REPORT_PATTERN.format(first=first, last=last)
        heading = (f"gate: runs {first}-{last} ({len(run_ids)} runs): {written} attorney rows, ")
    if error:
        logging.error(error)
        return 1

    logging.info(f"{heading}{report['skipped_failed']} failed rows left out")
    log_counts(rows)
    log_retainer_counts(rows)
    logging.info(f"gate: wrote {path}")
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()
    pool = get_db_pool()
    try:
        if args.command == "check":
            if args.runs is not None:
                code = run_check(pool, at_text=args.at, runs_text=args.runs)
            else:
                code = run_check(pool, args.run, args.at)
        else:
            code = 1
    finally:
        pool.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
