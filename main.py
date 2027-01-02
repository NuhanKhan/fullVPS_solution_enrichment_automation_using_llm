import argparse
import logging
import sys

import psycopg
from googleapiclient.discovery import Resource
from psycopg_pool import ConnectionPool

from enrichment import board
from enrichment.board_runner import resume_board_run, run_board
from enrichment.budget import check_month
from enrichment.config import (
    BOARD_FILES,
    MATCH_RUN_EXPERT,
    OCR_BACKEND,
    OUTPUT_DIR,
    WORKERS,
)
from enrichment.db import get_db_pool
from enrichment.export import export_run
from enrichment.job_queue import get_run
from enrichment.llm import get_openrouter_client
from enrichment.local_ocr import check_health
from enrichment.match_pipeline import resume_match_run, run_match_pipeline
from enrichment.pdf_text import get_ocr_client
from enrichment.pipeline import prepare_retry, resume_run, retry_plan, run_pipeline
from enrichment.run_lock import release_run_lock
from enrichment.run_plan import (
    largest_row_message,
    left_out_message,
    scan_not_read_message,
)
from enrichment.sheets import get_service


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract attorney and case data from complaint PDFs.")
    parser.add_argument("--link", default=None,
                        help="Google Sheets link, copied while the input tab is open (or a bare sheet id)")
    parser.add_argument("--expert", default=None,
                        help="prompt file name in prompts/experts, without .txt (not needed with --resume)")
    parser.add_argument("--input-tab", default=None, help="overrides the tab in the link")
    parser.add_argument("--output-tab", default=None,
                        help="tab to write results to (default: a new 'Output run <run id>' tab)")
    parser.add_argument("--start-row", type=int, default=2, help="first sheet row to process")
    parser.add_argument("--limit", type=int, default=None, help="max rows to process")
    parser.add_argument("--skip-done-tab", action="append", dest="skip_done_tabs", default=None,
                        help="tab of the same file that already holds results: its complaints are left out "
                             "(may be given more than once)")
    parser.add_argument("--claims-filter", action="store_true",
                        help="read only the complaints the sheet's Claims column says can fit, and never "
                             "pay OCR for the unlikely ones")
    parser.add_argument("--workers", type=positive_int, default=WORKERS, help="parallel row workers")
    parser.add_argument("--resume", type=int, default=None,
                        help="continue a stopped run: requeue its working jobs and process the rest")
    parser.add_argument("--export", type=int, default=None,
                        help="write the CSV and the tab of an earlier run again, then exit")
    parser.add_argument("--retry-failed", type=int, default=None,
                        help="retry only the failed rows of a finished run, then export again")
    parser.add_argument("--no-email-lookup", action="store_true", help="skip the paid Perplexity email lookup")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what the run would do and roughly cost, then stop. Nothing is paid or written")
    parser.add_argument("--max-cost", type=float, default=None, help="stop claiming new rows once this many dollars are spent")
    parser.add_argument("--board", default=None,
                        help="link to a week tab on the job board: process every NOT STARTED row")
    parser.add_argument("--match", action="store_true",
                        help="read a whole tab with the neutral reader, let Jev pick the experts, "
                             "and run their prompts on every complaint")
    parser.add_argument("--home-expert", default=None,
                        help="with --match: the expert whose file this is, always asked on every complaint")
    parser.add_argument("--screened", default=None, metavar="CATEGORY",
                        help="with --match: only the PRIORITY cases of this screened category that one of our "
                             "HubSpot experts covers, matched with those experts")
    parser.add_argument("--screened-cases", choices=("covered", "uncovered", "all"), default="covered",
                        help="with --screened: the cases one of our experts covers by job title (default), the "
                             "ones none covers, or both")
    parser.add_argument("--screened-decision", choices=("PRIORITY", "REVIEW"), default="PRIORITY",
                        help="with --screened: run the REVIEW cases instead of the PRIORITY ones")
    parser.add_argument("--files", type=positive_int, default=BOARD_FILES,
                        help="files processed at the same time on the board")
    parser.add_argument("--rows", default=None,
                        help="only these week tab rows, for example 14,16,33 or 2-5 (with --board)")
    prompt_change = parser.add_mutually_exclusive_group()
    prompt_change.add_argument("--redo-changed", action="store_true",
                               help="extract again the rows made with an older version of the prompt (paid)")
    prompt_change.add_argument("--keep-old", action="store_true",
                               help="use the cached answers from an older version of the prompt (free)")
    args = parser.parse_args()
    if (args.skip_done_tabs or args.claims_filter) and (
            args.board is not None or args.match or args.resume is not None
            or args.retry_failed is not None or args.export is not None):
        parser.error("--skip-done-tab and --claims-filter only work on a new expert run: "
                     "do not pass --board, --match, --resume, --retry-failed or --export")
    if args.home_expert is not None and not args.match:
        parser.error("--home-expert only works with --match")
    if args.screened is not None and (not args.match or args.home_expert is not None):
        parser.error("--screened only works with --match, and without --home-expert")
    if args.screened_decision != "PRIORITY" and args.screened is None:
        parser.error("--screened-decision only works with --screened")
    if args.screened_cases != "covered" and args.screened is None:
        parser.error("--screened-cases only works with --screened")
    if args.match:
        if not args.link:
            parser.error("--match needs --link")
        if args.rows is not None:
            parser.error("--rows only works with --board")
        if (args.expert is not None or args.board is not None or args.resume is not None
                or args.retry_failed is not None or args.export is not None):
            parser.error("--match runs a whole tab, do not pass --expert, --board, --resume, "
                         "--retry-failed or --export")
        if not args.dry_run and args.max_cost is None:
            parser.error("a match run makes paid calls: give --max-cost, or --dry-run")
        return args
    if args.rows is not None:
        if args.board is None:
            parser.error("--rows only works with --board")
        rows_wanted, error = board.parse_rows(args.rows)
        if error:
            parser.error(error)
        args.rows = rows_wanted
    if args.board is not None:
        if args.export is not None or args.resume is not None or args.link or args.retry_failed is not None:
            parser.error("--board reads the files from the week tab, do not pass --link, --resume, "
                         "--export or --retry-failed")
    elif args.retry_failed is not None:
        if args.link or args.resume is not None or args.export is not None:
            parser.error("--retry-failed works on its own, do not pass --link, --resume or --export")
    elif args.export is not None:
        if args.link or args.resume is not None:
            parser.error("--export re-exports an existing run, do not pass --link or --resume")
    elif args.resume is None:
        if not args.link:
            parser.error("--link is required unless --resume is given")
        if not args.expert:
            parser.error("--expert is required unless --resume is given")
    else:
        if args.link:
            parser.error("--resume continues an existing run, do not pass --link")
    return args


def prompt_change_mode(args: argparse.Namespace) -> str:
    if args.redo_changed:
        return "redo"
    if args.keep_old:
        return "keep"
    return "stop"


def export_after_run(service: Resource, pool: ConnectionPool, summary: dict | None,
                     output_dir: str = OUTPUT_DIR,
                     lock_connection: psycopg.Connection | None = None) -> dict | None:
    """Export a run only when its summary says no jobs are left.

    A summary without jobs_left is not a plain finished run (for example a board run, which exports
    inside its own end), so it is never exported from here. lock_connection is passed by a retry,
    which still holds the run lock, so the export does not take it again.
    """

    if not summary or "run_id" not in summary or "jobs_left" not in summary:
        return None
    run_id = summary["run_id"]
    jobs_left = summary["jobs_left"]
    if jobs_left > 0:
        logging.warning(f"run {run_id}: {jobs_left} jobs left, not exported yet, "
                        f"continue with --resume {run_id}")
        return None
    result, error = export_run(service, pool, run_id, output_dir, lock_connection=lock_connection)
    if error:
        logging.error(f"{error}; the rows are in the database, retry with --export {run_id}")
        return None
    logging.info(f"run {run_id}: {result['rows']} rows in {result['csv_path']} and tab {result['tab']!r}")
    return result


def resume_existing_run(pool: ConnectionPool, service: Resource, mistral_client, openrouter_client,
                        run_id: int, expert: str | None, workers: int, max_cost: float | None,
                        output_dir: str,
                        lock_connection: psycopg.Connection | None = None) -> tuple[dict | None, str | None]:
    """Continue a board run with its board row up to date, any other run as before.

    lock_connection is passed in only by a retry, which already holds the run lock and keeps it
    until the workers and the export are done.
    """

    run, error = get_run(pool, run_id)
    if error:
        return (None, error)
    if run is not None and board.board_settings(run["settings"]):
        return resume_board_run(pool, service, mistral_client, openrouter_client, run_id, expert,
                                workers, max_cost, output_dir, lock_connection=lock_connection)
    if run is not None and run.get("expert") == MATCH_RUN_EXPERT:
        return resume_match_run(pool, mistral_client, openrouter_client, run_id, expert, workers,
                                max_cost, lock_connection=lock_connection)
    return resume_run(pool, mistral_client, openrouter_client, run_id, expert, workers, max_cost,
                      lock_connection=lock_connection)


def finish_resumed_run(service: Resource, pool: ConnectionPool, summary: dict | None,
                       error: str | None, output_dir: str = OUTPUT_DIR,
                       lock_connection: psycopg.Connection | None = None) -> tuple[dict | None, str | None]:
    """What main does after a resume: a board run was already finished by its own end.

    The board path exports inside finish_file, so a board summary is never exported here, also
    when it has no jobs_left key. A board row that ended in error fails the command.
    lock_connection is passed by a retry, which still holds the run lock.
    """

    if error or not summary:
        return (summary, error)
    if summary.get("board"):
        if summary.get("status") == "error":
            message = summary.get("error")
            if not message:
                message = f"resume: run {summary.get('run_id')} ended in error"
            return (summary, message)
        return (summary, None)
    export_after_run(service, pool, summary, output_dir, lock_connection=lock_connection)
    return (summary, None)


def retry_summary(run_id: int, plan: dict, dry_run: bool) -> dict:
    """The way a retry reports the failed rows it found, without touching anything."""

    return {
        "run_id": run_id,
        "dry_run": dry_run,
        "retryable": len(plan["jobs"]),
        "kinds": plan["kinds"],
        "estimated_cost_usd": plan["estimated_cost_usd"],
        "largest": plan.get("largest"),
        "left_out": plan.get("left_out", 0),
        "scan_not_read": plan.get("scan_not_read", 0),
    }


def retry_failed_run(service: Resource, pool: ConnectionPool, mistral_client, openrouter_client,
                     run_id: int, workers: int, max_cost: float | None, dry_run: bool,
                     output_dir: str) -> tuple[dict | None, str | None]:
    """Retry only the failed rows of a finished run, then continue like --resume.

    A dry run lists how many rows would be retried per kind of error and the estimate, and changes
    nothing. With no failed rows the command only says so. Otherwise the failed jobs go back in the
    queue and the same resume path runs them, exports, and updates a board row when the run has one.
    """

    plan, error = retry_plan(pool, run_id)
    if error:
        return (None, error)
    left_out = left_out_message(plan.get("left_out", 0))
    if left_out:
        logging.info(left_out)
    scan_not_read = scan_not_read_message(plan.get("scan_not_read", 0))
    if scan_not_read:
        logging.info(scan_not_read)
    if not plan["jobs"]:
        logging.info(f"retry: run {run_id} has no failed rows to retry")
        return (retry_summary(run_id, plan, dry_run), None)
    if dry_run:
        for kind, count in plan["kinds"].items():
            logging.info(f"retry: {count} rows failed at {kind}")
        logging.info(f"retry: run {run_id}: {len(plan['jobs'])} rows would be retried, "
                     f"about ${plan['estimated_cost_usd']:.2f}")
        largest = largest_row_message(plan.get("largest"))
        if largest:
            logging.info(largest)
        return (retry_summary(run_id, plan, dry_run), None)

    _, error = check_month(pool)
    if error:
        return (None, error)

    prepared, error = prepare_retry(pool, service, run_id)
    if error:
        return (None, error)
    if not prepared["jobs"]:
        logging.info(f"retry: run {run_id} has no failed rows to retry")
        return (retry_summary(run_id, prepared, dry_run), None)

    lock_connection = prepared["lock_connection"]
    try:
        logging.info(f"retry: run {run_id}: {prepared['queued']} failed rows back in the queue")
        summary, error = resume_existing_run(
            pool, service, mistral_client, openrouter_client, run_id, None, workers, max_cost,
            output_dir, lock_connection=lock_connection,
        )
        if error:
            return (summary, error)
        return finish_resumed_run(service, pool, summary, error, output_dir,
                                  lock_connection=lock_connection)
    finally:
        release_run_lock(lock_connection)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
    # Library noise: pypdf font warnings, one line per HTTP request, Google discovery cache notice
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    args = parse_args()

    # Our own OCR service must be up before a run reads a scan, so a wrong setting or a stopped
    # service fails before a run is created. A dry run and an export never read a scan, so they
    # make no health check.
    if OCR_BACKEND == "local" and not args.dry_run and args.export is None:
        health_error = check_health(get_ocr_client(OCR_BACKEND))
        if health_error:
            logging.error(f"ocr: {health_error}")
            sys.exit(1)

    pool = get_db_pool()
    try:
        if args.board is not None:
            board_service = get_service()
            file_services = []
            for _ in range(args.files):
                file_services.append(get_service())
            mistral_client = get_ocr_client(OCR_BACKEND)
            openrouter_client = get_openrouter_client()
            summary, error = run_board(
                pool, board_service, file_services, mistral_client, openrouter_client, args.board,
                OUTPUT_DIR, args.workers, args.max_cost, args.dry_run, not args.no_email_lookup,
                prompt_change_mode(args), rows_wanted=args.rows,
            )
        else:
            service = get_service()
            if args.export is not None:
                summary, error = export_run(service, pool, args.export, OUTPUT_DIR)
            elif args.match:
                if args.dry_run:
                    mistral_client = None
                    openrouter_client = None
                else:
                    mistral_client = get_ocr_client(OCR_BACKEND)
                    openrouter_client = get_openrouter_client()
                summary, error = run_match_pipeline(
                    pool, service, mistral_client, openrouter_client, args.link, args.input_tab,
                    args.output_tab, args.start_row, args.limit, not args.no_email_lookup,
                    prompt_change_mode(args), args.dry_run, args.max_cost, args.workers,
                    home_expert=args.home_expert, screened=args.screened,
                    screened_decision=args.screened_decision, screened_cases=args.screened_cases,
                )
                if not error:
                    export_after_run(service, pool, summary)
            else:
                mistral_client = get_ocr_client(OCR_BACKEND)
                openrouter_client = get_openrouter_client()
                if args.retry_failed is not None:
                    if args.no_email_lookup or args.redo_changed or args.keep_old:
                        logging.warning("--retry-failed uses the email lookup and prompt change settings stored "
                                        "on the run; ignoring --no-email-lookup, --redo-changed and --keep-old")
                    summary, error = retry_failed_run(
                        service, pool, mistral_client, openrouter_client, args.retry_failed,
                        args.workers, args.max_cost, args.dry_run, OUTPUT_DIR,
                    )
                elif args.resume is not None:
                    if args.no_email_lookup or args.redo_changed or args.keep_old:
                        logging.warning("--resume uses the email lookup and prompt change settings stored on the run; "
                                        "ignoring --no-email-lookup, --redo-changed and --keep-old")
                    summary, error = resume_existing_run(
                        pool, service, mistral_client, openrouter_client, args.resume, args.expert,
                        args.workers, args.max_cost, OUTPUT_DIR,
                    )
                    summary, error = finish_resumed_run(service, pool, summary, error)
                else:
                    summary, error = run_pipeline(
                        pool, service, mistral_client, openrouter_client, args.link, args.expert,
                        args.input_tab, args.output_tab, args.start_row, args.limit, not args.no_email_lookup,
                        prompt_change_mode(args), args.dry_run, args.max_cost, args.workers,
                        skip_done_tabs=args.skip_done_tabs, claims_filter=args.claims_filter,
                    )
                    if not error:
                        export_after_run(service, pool, summary)
    finally:
        pool.close()

    if error:
        logging.error(error)
        sys.exit(1)

    logging.info(f"done: {summary}")


if __name__ == "__main__":
    main()
