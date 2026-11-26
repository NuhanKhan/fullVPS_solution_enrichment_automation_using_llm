import argparse
import logging
import sys

from psycopg_pool import ConnectionPool

from enrichment.cache_import import import_cache
from enrichment.config import CACHE_DIR, GRAFANA_DB_PASSWORD, GRAFANA_READER_ROLE
from enrichment.db import apply_schema, get_db_pool, list_tables
from enrichment.grafana_reader import GRAFANA_VIEWS, ensure_reader, reader_password
from enrichment.retention import counts_text, purge


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PostgreSQL tools for the pipeline.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="apply enrichment/schema.sql; safe to run again")

    import_cache_command = commands.add_parser("import-cache", help="copy the JSON cache into PostgreSQL once")
    import_cache_command.add_argument("--cache-dir", default=CACHE_DIR,
                                      help=f"folder with the JSON cache (default {CACHE_DIR})")
    purge_command = commands.add_parser(
        "purge", help="delete complaint texts and answers older than 90 days, then their CSV files"
    )
    purge_command.add_argument("--yes", action="store_true",
                               help="delete the rows; without it only the counts are printed")
    commands.add_parser("grafana-reader",
                        help="create or update the read-only role Grafana logs in with")
    return parser.parse_args()


def run_init(pool: ConnectionPool) -> None:
    _, error = apply_schema(pool)
    if error:
        logging.error(error)
        sys.exit(1)
    tables, error = list_tables(pool)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"schema applied, tables: {', '.join(tables)}")


def run_import_cache(pool: ConnectionPool, cache_dir: str) -> None:
    counts, error = import_cache(pool, cache_dir)
    if error:
        logging.error(error)
        sys.exit(1)
    logging.info(f"imported {counts['extracts']} extracts, {counts['ocr_texts']} OCR texts, "
                 f"skipped {counts['skipped']}")


def run_grafana_reader(pool: ConnectionPool, role: str, password_value: str) -> None:
    password, error = reader_password(password_value)
    if error:
        logging.error(error)
        sys.exit(1)
    ready, error = ensure_reader(pool, role, password)
    if error:
        logging.error(error)
        sys.exit(1)
    if not ready:
        logging.error("grafana-reader: the role was not created")
        sys.exit(1)
    logging.info(f"role {role} is ready: read-only, 15 s statement timeout, 5 connections, "
                 f"select on {', '.join(GRAFANA_VIEWS)}")


def run_purge(pool: ConnectionPool, dry_run: bool) -> None:
    counts, error = purge(pool, dry_run=dry_run)
    if counts:
        if dry_run:
            logging.info(f"purge (dry run): {counts_text(counts)}")
        else:
            logging.info(f"purge: {counts_text(counts)}")
    if error:
        logging.error(error)
        sys.exit(1)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()

    pool = get_db_pool()
    try:
        if args.command == "init":
            run_init(pool)
        elif args.command == "import-cache":
            run_import_cache(pool, args.cache_dir)
        elif args.command == "purge":
            run_purge(pool, dry_run=not args.yes)
        elif args.command == "grafana-reader":
            run_grafana_reader(pool, GRAFANA_READER_ROLE, GRAFANA_DB_PASSWORD)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
