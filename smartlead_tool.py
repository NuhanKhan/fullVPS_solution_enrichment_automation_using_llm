import argparse
import logging
import sys

import requests

from enrichment.config import SMARTLEAD_API_KEY
from enrichment.db import get_db_pool
from enrichment.smartlead_client import SmartleadClient
from enrichment.smartlead_copy import copy_all, report

API_KEY_MISSING = "smartlead: SMARTLEAD_API_KEY is not set in .env"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Copy Smartlead's campaigns, leads and sent emails into PostgreSQL. Read only."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    copy_command = commands.add_parser("copy", help="copy every campaign, or only the named ones")
    copy_command.add_argument("--campaign", type=int, action="append",
                              help="only this campaign id; repeat for several")
    copy_command.add_argument("--refresh", action="store_true",
                              help="read finished campaigns again (nothing is duplicated)")

    commands.add_parser("report", help="counts of what the local copy holds")
    return parser.parse_args()


def require_key(value: str | None) -> tuple[str | None, str | None]:
    if value is None or not value.strip():
        return None, API_KEY_MISSING
    return value, None


def run_copy(pool, api_key: str | None, campaign_ids: list[int] | None = None,
             refresh: bool = False) -> None:
    key, error = require_key(api_key)
    if error:
        logging.error(error)
        sys.exit(1)

    client = SmartleadClient(key, requests.Session())
    summary, error = copy_all(pool, client, campaign_ids, refresh)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"smartlead: copied {summary['campaigns']} campaigns, skipped "
                 f"{summary['skipped']}, {summary['leads']} leads, {summary['emails']} emails, "
                 f"{summary['failed']} failed")


def run_report(pool) -> None:
    counts, error = report(pool)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"smartlead: {counts['campaigns']} campaigns, {counts['campaigns_done']} done, "
                 f"{counts['campaigns_not_done']} not done, "
                 f"{counts['campaigns_with_error']} with an error")
    logging.info(f"smartlead: {counts['leads']} leads, {counts['distinct_lead_emails']} distinct "
                 f"lead emails")
    logging.info(f"smartlead: {counts['sent_emails']} sent emails, "
                 f"{counts['distinct_people_emailed']} distinct people emailed")
    logging.info(f"smartlead: {counts['people_no_longer_in_leads']} people in the emails are no "
                 "longer in any lead list")
    logging.info(f"smartlead: {counts['bounced']} bounced emails: "
                 f"{counts['bounced_sender']} sender_bounce, {counts['bounced_other']} not")
    logging.info(f"smartlead: emails per category: {counts['emails_per_category']}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    args = parse_args()

    pool = get_db_pool()
    try:
        if args.command == "copy":
            run_copy(pool, SMARTLEAD_API_KEY, args.campaign, args.refresh)
        elif args.command == "report":
            run_report(pool)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
