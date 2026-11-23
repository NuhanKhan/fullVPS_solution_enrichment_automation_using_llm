import argparse
import logging
import sys

from enrichment.answer_key import load_answer_key
from enrichment.db import get_db_pool
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.match_baseline import MIN_SCORE, TOP, predict
from enrichment.match_eval import evaluate, format_report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate expert profiles and score the free match baseline against the answer key."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    profiles = commands.add_parser("profiles", help="validate the expert profiles file")
    profiles.add_argument("--path", default=DEFAULT_PROFILES_PATH)

    run_eval = commands.add_parser("eval", help="run the word-overlap baseline on the extract answer key")
    run_eval.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    return parser.parse_args()


def check_profiles(path: str) -> tuple[dict | None, int]:
    profiles, error = load_profiles(path)
    if error:
        logging.error(error)
        return None, 1
    logging.info(f"{len(profiles)} valid profiles from {path}")
    return profiles, 0


def run_eval(path: str) -> int:
    profiles, status = check_profiles(path)
    if status:
        return status

    pool = get_db_pool()
    try:
        cases, error = load_answer_key(pool)
    finally:
        pool.close()
    if error:
        logging.error(error)
        return 1

    predictions = {case["url"]: predict(case, profiles, MIN_SCORE, TOP) for case in cases}
    logging.info(format_report(evaluate(cases, predictions)))
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()

    if args.command == "profiles":
        _profiles, status = check_profiles(args.path)
        sys.exit(status)
    sys.exit(run_eval(args.path))


if __name__ == "__main__":
    main()
