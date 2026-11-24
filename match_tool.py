import argparse
import logging
import sys

from enrichment.answer_key import load_answer_key
from enrichment.db import get_db_pool
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.llm import get_openrouter_client
from enrichment.match_baseline import MIN_SCORE, TOP, predict
from enrichment.match_eval import evaluate, format_report
from enrichment.match_run import run_ai_eval
from enrichment.match_sample import sample_cases
from enrichment.matchmaker import load_match_prompts, match_version


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate expert profiles, score the free baseline, or run the AI matchmaker test."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    profiles = commands.add_parser("profiles", help="validate the expert profiles file")
    profiles.add_argument("--path", default=DEFAULT_PROFILES_PATH)

    run_eval = commands.add_parser("eval", help="run the word-overlap baseline on the extract answer key")
    run_eval.add_argument("--path", default=DEFAULT_PROFILES_PATH)

    ai_eval = commands.add_parser("ai-eval", help="run the AI matchmaker and the baseline on the same sample")
    ai_eval.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    ai_eval.add_argument("--per-expert", type=int, default=10)
    ai_eval.add_argument("--seed", type=int, default=1)
    ai_eval.add_argument("--max-cost", type=float, default=None)
    ai_eval.add_argument("--workers", type=int, default=5)
    ai_eval.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "ai-eval" and not args.dry_run and args.max_cost is None:
        parser.error("ai-eval makes paid calls: give --max-cost, or --dry-run")
    return args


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


def run_ai_eval_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    prompts, error = load_match_prompts()
    if error:
        logging.error(error)
        return 1

    pool = get_db_pool()
    try:
        cases, error = load_answer_key(pool)
        if error:
            logging.error(error)
            return 1

        sample, short = sample_cases(cases, args.per_expert, args.seed)
        version = match_version(prompts, profiles)
        client = None if args.dry_run else get_openrouter_client()
        result, error = run_ai_eval(
            pool, client, prompts, profiles, sample, version,
            workers=args.workers, max_cost=args.max_cost, dry_run=args.dry_run,
            short_experts=short,
        )
    finally:
        pool.close()

    if error:
        logging.error(error)
        return 1

    if result["dry_run"]:
        logging.info(
            f"cases {result['cases']}, stored {result['stored']}, to ask {result['to_ask']}, "
            f"estimate ${result['estimate']:.4f}"
        )
        for expert in sorted(result["short_experts"]):
            counts = result["short_experts"][expert]
            logging.info(
                f"short: {expert} strong {counts['strong_fit']}, "
                f"possible {counts['possible_fit']}, not_fit {counts['not_fit']}"
            )
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()

    if args.command == "profiles":
        _profiles, status = check_profiles(args.path)
        sys.exit(status)
    if args.command == "eval":
        sys.exit(run_eval(args.path))
    sys.exit(run_ai_eval_command(args))


if __name__ == "__main__":
    main()
