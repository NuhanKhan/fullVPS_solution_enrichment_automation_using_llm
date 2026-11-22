import argparse
import logging
import sys

from enrichment.config import OUTPUT_TAB, WORKERS
from enrichment.db import get_db_pool
from enrichment.llm import get_openrouter_client
from enrichment.pdf_text import get_mistral_client
from enrichment.pipeline import resume_run, run_pipeline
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
    parser.add_argument("--output-tab", default=OUTPUT_TAB)
    parser.add_argument("--start-row", type=int, default=2, help="first sheet row to process")
    parser.add_argument("--limit", type=int, default=None, help="max rows to process")
    parser.add_argument("--workers", type=positive_int, default=WORKERS, help="parallel row workers")
    parser.add_argument("--resume", type=int, default=None,
                        help="continue a stopped run: requeue its stale jobs and process the rest")
    parser.add_argument("--no-email-lookup", action="store_true", help="skip the paid Perplexity email lookup")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what the run would do and roughly cost, then stop. Nothing is paid or written")
    parser.add_argument("--max-cost", type=float, default=None, help="stop claiming new rows once this many dollars are spent")
    prompt_change = parser.add_mutually_exclusive_group()
    prompt_change.add_argument("--redo-changed", action="store_true",
                               help="extract again the rows made with an older version of the prompt (paid)")
    prompt_change.add_argument("--keep-old", action="store_true",
                               help="use the cached answers from an older version of the prompt (free)")
    args = parser.parse_args()
    if args.resume is None:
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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Library noise: pypdf font warnings, one line per HTTP request, Google discovery cache notice
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    args = parse_args()

    pool = get_db_pool()
    mistral_client = get_mistral_client()
    openrouter_client = get_openrouter_client()
    try:
        if args.resume is not None:
            if args.no_email_lookup or args.redo_changed or args.keep_old:
                logging.warning("--resume uses the email lookup and prompt change settings stored on the run; "
                                "ignoring --no-email-lookup, --redo-changed and --keep-old")
            summary, error = resume_run(
                pool, mistral_client, openrouter_client, args.resume, args.expert, args.workers,
                args.max_cost,
            )
        else:
            service = get_service()
            summary, error = run_pipeline(
                pool, service, mistral_client, openrouter_client, args.link, args.expert,
                args.input_tab, args.output_tab, args.start_row, args.limit, not args.no_email_lookup,
                prompt_change_mode(args), args.dry_run, args.max_cost, args.workers,
            )
    finally:
        pool.close()

    if error:
        logging.error(error)
        sys.exit(1)

    logging.info(f"done: {summary}")


if __name__ == "__main__":
    main()
