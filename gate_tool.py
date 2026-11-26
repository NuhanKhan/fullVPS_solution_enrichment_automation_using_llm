"""Entry point: gate_tool.py check --run N [--at TIME].

Reads one finished run and the copied mailing history, and writes a local CSV saying who may be
emailed and why. It never sends anything and never changes a database row.
"""

import argparse
import csv
import logging
import os
import sys

from enrichment.config import (
    CAMPAIGN_EXPERTS_PATH,
    EMAIL_LOOKUP_RULES_PATH,
    GATE_HISTORY_MAX_AGE_HOURS,
    GATE_REPORT_PATTERN,
)
from enrichment.db import get_db_pool
from enrichment.gate_store import (
    check_run,
    database_clock,
    load_campaign_experts,
)
from enrichment.gatekeeper import REPORT_FIELDS, as_datetime
from enrichment.lookup_rules import load_lookup_rules
from enrichment.run_lock import acquire_run_lock, release_run_lock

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
        description="Say who may be emailed for a finished run. It writes a CSV and sends nothing."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check one finished run")
    check.add_argument("--run", type=int, required=True, help="the finished run id")
    check.add_argument("--at", default=None,
                       help="the check time (ISO 8601, UTC when no zone is given); "
                            "default: the database clock")
    return parser.parse_args()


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


def write_report(run_id: int, rows: list[dict]) -> tuple[int | None, str | None]:
    path = GATE_REPORT_PATTERN.format(run_id=run_id)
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


def log_counts(rows: list[dict]) -> None:
    counts = {}
    for row in rows:
        counts[row["reason"]] = counts.get(row["reason"], 0) + 1
    for reason in sorted(counts, key=reason_order):
        logging.info(f"gate: {reason}: {counts[reason]}")


def run_check(pool, run_id: int, at_text: str | None = None) -> int:
    rules, error = load_lookup_rules(EMAIL_LOOKUP_RULES_PATH)
    if error:
        logging.error(f"gate: {error}")
        return 1
    campaign_experts, error = load_campaign_experts(CAMPAIGN_EXPERTS_PATH)
    if error:
        logging.error(error)
        return 1

    check_time, error = check_time_from(at_text, pool)
    if error:
        logging.error(error)
        return 1

    lock, error = acquire_run_lock(pool.conninfo, run_id)
    if error:
        if error.startswith("db:"):
            logging.error(f"gate: could not lock run {run_id}")
        else:
            logging.error(f"gate: run {run_id} is being worked on by another process")
        return 1
    try:
        return write_checked_report(pool, run_id, check_time, rules, campaign_experts)
    finally:
        release_run_lock(lock)


def write_checked_report(pool, run_id: int, check_time, rules: dict,
                         campaign_experts: dict) -> int:
    """Read and write the report while the run lock protects it from retention."""

    report, error = check_run(pool, run_id, check_time, rules, campaign_experts)
    if error:
        logging.error(error)
        return 1

    age = report["copy_age_hours"]
    if age is not None and age > GATE_HISTORY_MAX_AGE_HOURS:
        logging.warning(f"gate: the mailing history was copied {age:.0f} hours ago, older than "
                        f"{GATE_HISTORY_MAX_AGE_HOURS} hours: this answer may be out of date")

    rows = report["rows"]
    written, error = write_report(run_id, rows)
    if error:
        logging.error(error)
        return 1

    logging.info(f"gate: run {run_id}: {written} attorney rows, "
                 f"{report['skipped_failed']} failed rows left out")
    log_counts(rows)
    logging.info(f"gate: wrote {GATE_REPORT_PATTERN.format(run_id=run_id)}")
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()
    pool = get_db_pool()
    try:
        if args.command == "check":
            code = run_check(pool, args.run, args.at)
        else:
            code = 1
    finally:
        pool.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
