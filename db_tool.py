import argparse
import logging
import sys

from enrichment.db import apply_schema, get_db_pool, list_tables


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create the PostgreSQL tables the pipeline needs.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="apply enrichment/schema.sql; safe to run again")
    return parser.parse_args()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parse_args()

    pool = get_db_pool()
    try:
        _, error = apply_schema(pool)
        if error:
            logging.error(error)
            sys.exit(1)
        tables, error = list_tables(pool)
        if error:
            logging.error(error)
            sys.exit(1)
        logging.info(f"schema applied, tables: {', '.join(tables)}")
    finally:
        pool.close()


if __name__ == "__main__":
    main()
