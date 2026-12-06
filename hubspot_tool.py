import argparse
import logging
import sys

import requests

from enrichment.config import HUBSPOT_SERVICE_KEY
from enrichment.db import get_db_pool
from enrichment.expert_contacts import link_expert, list_links, unlink_expert
from enrichment.hubspot_client import HubspotClient
from enrichment.hubspot_copy import copy_experts, report

API_KEY_MISSING = "hubspot: HUBSPOT_SERVICE_KEY is not set in .env"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Copy HubSpot's expert contacts into PostgreSQL, and link prompt keys to them."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("copy", help="read every expert contact and save the complete read")
    commands.add_parser("report", help="counts of what the local copy holds")

    link = commands.add_parser("link", help="link an expert prompt key to a HubSpot contact")
    link.add_argument("expert", help="a prompt key: prompts/experts/<expert>.txt")
    link.add_argument("contact_id", type=int, help="a contact_id in the local HubSpot copy")
    unlink = commands.add_parser("unlink", help="remove an expert's contact link")
    unlink.add_argument("expert", help="a prompt key: prompts/experts/<expert>.txt")
    commands.add_parser("links", help="show the link of every prompt key")
    return parser.parse_args()


def require_key(value: str | None) -> tuple[str | None, str | None]:
    if value is None or not value.strip():
        return None, API_KEY_MISSING
    return value, None


def run_copy(pool, api_key: str | None) -> None:
    key, error = require_key(api_key)
    if error:
        logging.error(error)
        sys.exit(1)

    client = HubspotClient(key, requests.Session())
    summary, error = copy_experts(pool, client)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"hubspot: saved {summary['stored']} experts, {summary['new']} new, "
                 f"{summary['updated']} updated, {summary['gone']} gone, "
                 f"{summary['skipped']} skipped, {summary['retainers']} active retainers")


def run_report(pool) -> None:
    counts, error = report(pool)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"hubspot: {counts['experts']} experts, {counts['gone']} gone")
    logging.info(f"hubspot: by sign: {counts['signs']}")
    logging.info(f"hubspot: {counts['no_contact_type']} with no Contact Type")
    logging.info(f"hubspot: by contact type: {counts['by_contact_type']}")
    logging.info(f"hubspot: by lifecycle stage: {counts['by_lifecycle_stage']}")
    logging.info(f"hubspot: {counts['with_email']} with an email, "
                 f"{counts['with_bio']} with a bio, {counts['with_cv']} with a CV")
    logging.info(f"hubspot: last copied at {counts['last_copied_at']}")


def run_link(pool, expert: str, contact_id: int) -> None:
    linked, error = link_expert(pool, expert, contact_id)
    if error:
        logging.error(error)
        sys.exit(1)
    if not linked:
        logging.error(f"hubspot: {expert} was not linked")
        sys.exit(1)
    logging.info(f"hubspot: linked {expert}")


def run_unlink(pool, expert: str) -> None:
    removed, error = unlink_expert(pool, expert)
    if error:
        logging.error(error)
        sys.exit(1)
    if not removed:
        logging.error(f"hubspot: {expert} was not unlinked")
        sys.exit(1)
    logging.info(f"hubspot: unlinked {expert}")


def run_links(pool) -> None:
    states, error = list_links(pool)
    if error:
        logging.error(error)
        sys.exit(1)
    for state in states:
        if state["state"] == "not linked":
            logging.info(f"{state['expert']}: not linked")
        else:
            logging.info(f"{state['expert']}: contact {state['contact_id']}, {state['state']}")
    linked = len([state for state in states if state["state"] != "not linked"])
    retainers = len([state for state in states if state["state"] == "retainer yes"])
    not_linked = len(states) - linked
    logging.info(f"hubspot: {linked} linked, {retainers} retainers, {not_linked} not linked")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    args = parse_args()

    pool = get_db_pool()
    try:
        if args.command == "copy":
            run_copy(pool, HUBSPOT_SERVICE_KEY)
        elif args.command == "report":
            run_report(pool)
        elif args.command == "link":
            run_link(pool, args.expert, args.contact_id)
        elif args.command == "unlink":
            run_unlink(pool, args.expert)
        elif args.command == "links":
            run_links(pool)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
