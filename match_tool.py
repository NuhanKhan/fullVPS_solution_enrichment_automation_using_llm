import argparse
import logging
import sys

from enrichment.answer_key import load_answer_key
from enrichment.compare_summaries import run_compare_summaries
from enrichment.config import (
    JEV_FIT_THRESHOLD,
    JEV_MAX_MATCHES,
    JEV_MODEL,
    JEV_STRONG_THRESHOLD,
    MATCH_CHECK_BELOW_TOTAL,
    MATCH_CHECK_PER_EXPERT,
    MATCH_CHECK_POSSIBLE_TOTAL,
    MATCH_CHECK_STRONG_TOTAL,
    OCR_BACKEND,
    OPENROUTER_API_KEY,
)
from enrichment.db import get_db_pool
from enrichment.decisions import get_decisions_session
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.jev_match import JevEngine, jev_version, load_jev_question
from enrichment.llm import get_openrouter_client
from enrichment.local_ocr import check_health
from enrichment.match_baseline import MIN_SCORE, TOP, predict
from enrichment.match_check_run import run_check_report, run_check_unjudged
from enrichment.match_compare import compare_engines
from enrichment.match_eval import evaluate, format_report
from enrichment.match_run import load_readings, reader_cases, run_ai_eval
from enrichment.match_sample import sample_cases
from enrichment.match_thresholds import (
    format_threshold_table,
    load_jev_entries,
    threshold_table,
)
from enrichment.matchmaker import DeepSeekEngine, load_match_prompts, match_version
from enrichment.pdf_text import get_ocr_client
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.reader_run import run_read

ENGINES = ("deepseek", "jev")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate expert profiles, score the baseline, or test and compare the matchmakers."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    profiles = commands.add_parser("profiles", help="validate the expert profiles file")
    profiles.add_argument("--path", default=DEFAULT_PROFILES_PATH)

    run_eval = commands.add_parser("eval", help="run the word-overlap baseline on the extract answer key")
    run_eval.add_argument("--path", default=DEFAULT_PROFILES_PATH)

    ai_eval = commands.add_parser("ai-eval", help="run one engine and the baseline on the same sample")
    ai_eval.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    ai_eval.add_argument("--engine", choices=ENGINES, default="deepseek")
    ai_eval.add_argument("--per-expert", type=int, default=10)
    ai_eval.add_argument("--seed", type=int, default=1)
    ai_eval.add_argument("--max-cost", type=float, default=None)
    ai_eval.add_argument("--workers", type=int, default=5)
    ai_eval.add_argument("--dry-run", action="store_true")
    ai_eval.add_argument("--summary", choices=("expert", "reader"), default="expert")

    compare = commands.add_parser("compare", help="compare both engines on the cases both answered")
    compare.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    compare.add_argument("--per-expert", type=int, default=10)
    compare.add_argument("--seed", type=int, default=1)

    thresholds = commands.add_parser("thresholds", help="score Jev at every threshold on both halves")
    thresholds.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    thresholds.add_argument("--per-expert", type=int, default=10)
    thresholds.add_argument("--seed", type=int, default=1)

    check = commands.add_parser(
        "check-unjudged", help="ask the expert prompt for pairs Jev predicted but nobody judged",
    )
    check.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    check.add_argument("--per-expert", type=int, default=10)
    check.add_argument("--seed", type=int, default=1)
    check.add_argument("--check-seed", type=int, default=1)
    check.add_argument("--strong", type=int, default=MATCH_CHECK_STRONG_TOTAL)
    check.add_argument("--possible", type=int, default=MATCH_CHECK_POSSIBLE_TOTAL)
    check.add_argument("--below", type=int, default=MATCH_CHECK_BELOW_TOTAL)
    check.add_argument("--per-expert-pairs", type=int, default=MATCH_CHECK_PER_EXPERT)
    check.add_argument("--max-cost", type=float, default=None)
    check.add_argument("--workers", type=int, default=5)
    check.add_argument("--dry-run", action="store_true")

    report = commands.add_parser("check-report", help="print a stored check again, for free")
    report.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    report.add_argument("--seed", type=int, default=1)
    report.add_argument("--check-seed", type=int, default=1)

    read = commands.add_parser(
        "read", help="read a sample of complaints with the neutral reader",
    )
    read.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    read.add_argument("--per-expert", type=int, default=10)
    read.add_argument("--seed", type=int, default=1)
    read.add_argument("--limit", type=int, default=150)
    read.add_argument("--max-cost", type=float, default=None)
    read.add_argument("--workers", type=int, default=5)
    read.add_argument("--dry-run", action="store_true")

    summaries = commands.add_parser(
        "compare-summaries", help="compare Jev on the expert and the reader summaries, for free",
    )
    summaries.add_argument("--path", default=DEFAULT_PROFILES_PATH)
    summaries.add_argument("--per-expert", type=int, default=10)
    summaries.add_argument("--seed", type=int, default=1)

    args = parser.parse_args()
    if args.command == "ai-eval" and not args.dry_run and args.max_cost is None:
        parser.error("ai-eval makes paid calls: give --max-cost, or --dry-run")
    if args.command == "ai-eval" and args.summary == "reader" and args.engine != "jev":
        parser.error("--summary reader needs --engine jev")
    if args.command == "check-unjudged" and not args.dry_run and args.max_cost is None:
        parser.error("check-unjudged makes paid calls: give --max-cost, or --dry-run")
    if args.command == "read" and not args.dry_run and args.max_cost is None:
        parser.error("read makes paid calls: give --max-cost, or --dry-run")
    return args


def check_profiles(path: str) -> tuple[dict | None, int]:
    profiles, error = load_profiles(path)
    if error:
        logging.error(error)
        return None, 1
    logging.info(f"{len(profiles)} valid profiles from {path}")
    return profiles, 0


def build_engine(args: argparse.Namespace, profiles: dict,
                 reader_version_value: str | None = None) -> tuple[object | None, str | None]:
    """Build the chosen engine. A dry run builds no client and no session.

    With --summary reader the Jev engine reads the neutral summary and its version holds the
    reader's version, so the two answers of one case are stored apart.
    """

    if args.engine == "deepseek":
        prompts, error = load_match_prompts()
        if error:
            return None, error
        client = None if args.dry_run else get_openrouter_client()
        return DeepSeekEngine(client, prompts, profiles), None

    question, error = load_jev_question()
    if error:
        return None, error
    session = None if args.dry_run else get_decisions_session()
    summary_mode = getattr(args, "summary", "expert")
    return JevEngine(
        session, OPENROUTER_API_KEY, JEV_MODEL, question, profiles,
        JEV_FIT_THRESHOLD, JEV_STRONG_THRESHOLD, JEV_MAX_MATCHES,
        summary_mode=summary_mode, reader_version=reader_version_value,
    ), None


def ocr_health_error(dry_run: bool) -> str | None:
    """Why our own OCR service cannot be used, when this command is going to use it."""

    if dry_run or OCR_BACKEND != "local":
        return None
    return check_health(get_ocr_client(OCR_BACKEND))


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

    reader_value = None
    if args.summary == "reader":
        template, error = load_reader_prompt()
        if error:
            logging.error(error)
            return 1
        reader_value = reader_version(template)

    engine, error = build_engine(args, profiles, reader_value)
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
        if args.summary == "reader":
            readings, error = load_readings(pool, sample, reader_value)
            if error:
                logging.error(error)
                return 1
            sample = reader_cases(sample, readings)
            logging.info(f"reader: {len(sample)} cases have a stored reading")

        result, error = run_ai_eval(
            pool, engine, profiles, sample,
            workers=args.workers, max_cost=args.max_cost, dry_run=args.dry_run,
            short_experts=short,
        )
    finally:
        pool.close()

    if error:
        logging.error(error)
        return 1

    if args.dry_run:
        logging.info(
            f"{args.engine}: cases {result['cases']}, stored {result['stored']}, "
            f"to ask {result['to_ask']}, estimate ${result['estimate']:.4f}"
        )
        for expert in sorted(result["short_experts"]):
            counts = result["short_experts"][expert]
            logging.info(
                f"short: {expert} strong {counts['strong_fit']}, "
                f"possible {counts['possible_fit']}, not_fit {counts['not_fit']}"
            )
    return 0


def run_compare_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    prompts, error = load_match_prompts()
    if error:
        logging.error(error)
        return 1
    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1

    pool = get_db_pool()
    try:
        cases, error = load_answer_key(pool)
        if error:
            logging.error(error)
            return 1

        sample, _short = sample_cases(cases, args.per_expert, args.seed)
        result, error = compare_engines(
            pool, sample,
            match_version(prompts, profiles),
            jev_version(profiles, question, JEV_MODEL),
            profiles, JEV_FIT_THRESHOLD, JEV_STRONG_THRESHOLD, JEV_MAX_MATCHES,
        )
    finally:
        pool.close()

    if error:
        logging.error(error)
        return 1

    logging.info(result["report"])
    logging.info(f"cases both engines answered: {result['cases']}")
    return 0


def run_thresholds_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1

    pool = get_db_pool()
    try:
        cases, error = load_answer_key(pool)
        if error:
            logging.error(error)
            return 1

        sample, _short = sample_cases(cases, args.per_expert, args.seed)
        entries, error = load_jev_entries(pool, sample, jev_version(profiles, question, JEV_MODEL))
    finally:
        pool.close()

    if error:
        logging.error(error)
        return 1

    logging.info(format_threshold_table(threshold_table(sample, entries, JEV_MAX_MATCHES)))
    return 0


def run_check_unjudged_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    health_error = ocr_health_error(args.dry_run)
    if health_error:
        logging.error(f"ocr: {health_error}")
        return 1

    pool = get_db_pool()
    try:
        mistral_client = None
        openrouter_client = None
        if not args.dry_run:
            mistral_client = get_ocr_client(OCR_BACKEND)
            openrouter_client = get_openrouter_client()
        return run_check_unjudged(pool, mistral_client, openrouter_client, profiles, args)
    finally:
        pool.close()


def run_check_report_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    pool = get_db_pool()
    try:
        return run_check_report(pool, profiles, args)
    finally:
        pool.close()


def run_read_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    health_error = ocr_health_error(args.dry_run)
    if health_error:
        logging.error(f"ocr: {health_error}")
        return 1

    pool = get_db_pool()
    try:
        mistral_client = None
        openrouter_client = None
        if not args.dry_run:
            mistral_client = get_ocr_client(OCR_BACKEND)
            openrouter_client = get_openrouter_client()
        return run_read(pool, mistral_client, openrouter_client, profiles, args)
    finally:
        pool.close()


def run_compare_summaries_command(args: argparse.Namespace) -> int:
    profiles, status = check_profiles(args.path)
    if status:
        return status

    pool = get_db_pool()
    try:
        return run_compare_summaries(pool, profiles, args)
    finally:
        pool.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args()

    if args.command == "profiles":
        _profiles, status = check_profiles(args.path)
        sys.exit(status)
    if args.command == "eval":
        sys.exit(run_eval(args.path))
    if args.command == "compare":
        sys.exit(run_compare_command(args))
    if args.command == "thresholds":
        sys.exit(run_thresholds_command(args))
    if args.command == "check-unjudged":
        sys.exit(run_check_unjudged_command(args))
    if args.command == "check-report":
        sys.exit(run_check_report_command(args))
    if args.command == "read":
        sys.exit(run_read_command(args))
    if args.command == "compare-summaries":
        sys.exit(run_compare_summaries_command(args))
    sys.exit(run_ai_eval_command(args))


if __name__ == "__main__":
    main()
