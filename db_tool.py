import argparse
import logging
import sys

from psycopg_pool import ConnectionPool

from enrichment.cache_import import import_cache
from enrichment.config import CACHE_DIR
from enrichment.db import apply_schema, get_db_pool, list_tables


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PostgreSQL tools for the pipeline.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="apply enrichment/schema.sql; safe to run again")

    import_cache_command = commands.add_parser("import-cache", help="copy the JSON cache into PostgreSQL once")
    import_cache_command.add_argument("--cache-dir", default=CACHE_DIR,
                                      help=f"folder with the JSON cache (default {CACHE_DIR})")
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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()

    pool = get_db_pool()
    try:
        if args.command == "init":
            run_init(pool)
        elif args.command == "import-cache":
            run_import_cache(pool, args.cache_dir)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
