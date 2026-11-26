import csv
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from psycopg_pool import ConnectionPool

from enrichment.answer_key import load_answer_key, load_scales
from enrichment.budget import MonthBudget, check_month
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    ESTIMATED_COST_PER_CHECK,
    JEV_FIT_THRESHOLD,
    JEV_MODEL,
    JEV_STRONG_THRESHOLD,
    MATCH_CHECK_BELOW_MIN,
    MATCH_CHECK_WRONG_PATH,
)
from enrichment.fit_field import fit_is_missing
from enrichment.jev_match import jev_version, load_jev_question
from enrichment.match_check import (
    BANDS,
    build_check_report,
    format_check_report,
    plan_pairs,
)
from enrichment.match_run import error_kinds
from enrichment.match_sample import sample_cases
from enrichment.match_thresholds import load_jev_entries
from enrichment.pipeline import (
    error_kind,
    load_prompts,
    process_row,
    row_error,
    row_failed,
)
from enrichment.runner import CostGate
from enrichment.store import (
    load_check_pairs,
    load_usable_urls,
    peek_extract,
    record_tool_cost,
    save_check_pairs,
)

WRONG_HEADER = (
    "case", "expert", "band", "p0", "p1", "p2", "judged_fit", "fit_reason", "summary",
)


def load_fit_fields(profiles: dict) -> tuple[dict | None, str | None]:
    """The fit field each expert's prompt asks for, or None when it asks for no label."""

    fields = {}
    for expert in sorted(profiles):
        prompts, error = load_prompts(expert)
        if error:
            return None, error
        fields[expert] = prompts["fit_field"]
    return fields, None


def check_settings(args, fit_fields: dict) -> dict:
    """The pure chooser's settings, read from the command's options."""

    return {
        "seed": args.check_seed,
        "per_expert": args.per_expert_pairs,
        "totals": {
            "strong": args.strong,
            "possible": args.possible,
            "below": args.below,
        },
        "fit_threshold": JEV_FIT_THRESHOLD,
        "strong_threshold": JEV_STRONG_THRESHOLD,
        "below_min": MATCH_CHECK_BELOW_MIN,
        "fit_fields": fit_fields,
    }


def count_pairs(pairs: list[dict]) -> dict:
    """How many chosen pairs there are per band and expert."""

    counts = {band: {} for band in BANDS}
    for pair in pairs:
        band_counts = counts[pair["band"]]
        band_counts[pair["expert"]] = band_counts.get(pair["expert"], 0) + 1
    return counts


def answered_count(pool: ConnectionPool, pairs: list[dict],
                   fit_fields: dict) -> tuple[dict | None, str | None]:
    """How many pairs already have a saved answer with the fit label, so they cost nothing."""

    answered = 0
    for pair in pairs:
        entry, error = peek_extract(pool, pair["expert"], pair["url"])
        if error:
            return None, error
        if entry is None:
            continue
        if fit_is_missing(entry.get("extract") or {}, fit_fields.get(pair["expert"])):
            continue
        answered += 1
    return {"answered": answered, "to_ask": len(pairs) - answered}, None


def dry_run_summary(pool: ConnectionPool, pairs: list[dict], fit_fields: dict,
                    plan: dict | None = None) -> tuple[dict | None, str | None]:
    """What a check would ask and roughly cost. Nothing is called and nothing is stored."""

    answered, error = answered_count(pool, pairs, fit_fields)
    if error:
        return None, error

    summary = {
        "pairs": len(pairs),
        "per_band_expert": count_pairs(pairs),
        "answered": answered["answered"],
        "to_ask": answered["to_ask"],
        "estimate": answered["to_ask"] * ESTIMATED_COST_PER_CHECK,
        "unusable_urls": 0,
        "cannot_check": {},
        "judged_pairs": 0,
    }
    if plan is not None:
        summary["unusable_urls"] = plan["unusable_urls"]
        summary["cannot_check"] = plan["cannot_check"]
        summary["judged_pairs"] = plan["judged_pairs"]
    return summary, None


def reserve(gate: CostGate, state: dict, lock: threading.Lock) -> bool:
    """Count this worker as in flight, unless max_cost says the check is done."""

    with lock:
        average = 0.0
        if state["processed"] > 0:
            average = state["spent"] / state["processed"]
        projected = gate.total() + state["in_flight"] * average
        if gate.reached(projected):
            return False
        state["in_flight"] += 1
        return True


def run_checks(pool: ConnectionPool, mistral_client, openrouter_client, pairs: list[dict],
               workers: int, max_cost: float | None) -> tuple[dict | None, str | None]:
    """Ask the expert prompt for every chosen pair, with worker threads and one cost gate.

    The pairs are already stored. A pair with a saved answer costs nothing. The sheet, runs and
    jobs are never touched. Returns (stats, None) or (None, error) when a prompt cannot be read.
    """

    prompts_by_expert = {}
    for expert in sorted({pair["expert"] for pair in pairs}):
        prompts, error = load_prompts(expert)
        if error:
            return None, error
        prompts_by_expert[expert] = prompts

    month = MonthBudget(pool)
    gate = CostGate(max_cost, month)
    lock = threading.Lock()
    state = {
        "next": 0,
        "processed": 0,
        "asked": 0,
        "failed": 0,
        "in_flight": 0,
        "spent": 0.0,
        "errors": [],
    }

    def worker() -> None:
        while True:
            if not reserve(gate, state, lock):
                return

            with lock:
                index = state["next"]
                state["next"] += 1

            if index >= len(pairs):
                with lock:
                    state["in_flight"] -= 1
                return

            reservation, budget_error = month.reserve(ESTIMATED_COST_PER_CHECK, "match check")
            if budget_error:
                with lock:
                    state["errors"].append(budget_error)
                    state["in_flight"] -= 1
                return

            pair = pairs[index]
            row = {"row_index": index + 1, COMPLAINT_LINK_COLUMN: pair["url"]}
            output_rows, cost = process_row(
                pool, mistral_client, openrouter_client, prompts_by_expert[pair["expert"]],
                pair["expert"], row, lookup_enabled=False, redo_changed=False,
            )
            failed = row_failed(output_rows)
            error = row_error(output_rows)
            _recorded, record_error = record_tool_cost(
                pool, "match check", cost, not failed, reservation=reservation,
            )
            if record_error:
                month.settle(reservation, recorded=False)
                with lock:
                    state["errors"].append(record_error)

            with lock:
                state["asked"] += 1
                state["processed"] += 1
                state["in_flight"] -= 1
                state["spent"] += cost
                if failed:
                    state["failed"] += 1
                if error:
                    state["errors"].append(error)
            gate.add(cost)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="check") as executor:
        futures = [executor.submit(worker) for _ in range(workers)]
        for future in futures:
            future.result()

    return {
        "pairs": len(pairs),
        "asked": state["asked"],
        "failed": state["failed"],
        "cost": round(state["spent"], 6),
        "stopped_early": state["next"] < len(pairs),
        "stopped_by": gate.stopped_by or month.stopped_by,
        "errors": state["errors"],
    }, None


def load_pair_extracts(pool: ConnectionPool, pairs: list[dict]) -> tuple[dict | None, str | None]:
    """The saved extract of every pair, read without marking it used. A miss is None."""

    extracts = {}
    for pair in pairs:
        entry, error = peek_extract(pool, pair["expert"], pair["url"])
        if error:
            return None, error
        extracts[(pair["url"], pair["expert"])] = entry.get("extract") if entry else None
    return extracts, None


def build_report_from_db(pool: ConnectionPool, pairs: list[dict]) -> tuple[dict | None, str | None]:
    """Score the stored answers of the pairs. Nothing is called."""

    scales, error = load_scales()
    if error:
        return None, error
    extracts, error = load_pair_extracts(pool, pairs)
    if error:
        return None, error
    return build_check_report(pairs, extracts, scales), None


def write_wrong_pairs(path: str, wrong: list[dict]) -> tuple[int | None, str | None]:
    """Write one line per wrong pair. Returns (lines, None) or (None, "check: ...")."""

    rows = []
    for pair in wrong:
        rows.append([
            pair["case"],
            pair["expert"],
            pair["band"],
            pair["p0"],
            pair["p1"],
            pair["p2"],
            pair["judged_fit"],
            pair["fit_reason"],
            pair["summary"],
        ])

    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(WRONG_HEADER)
            writer.writerows(rows)
    except OSError as exc:
        return None, f"check: write {path}: {exc}"
    return len(rows), None


def log_dry_run(summary: dict) -> None:
    """Counts and expert keys only, never a url or a summary."""

    logging.info(f"check: {summary['pairs']} pairs, {summary['answered']} already answered, "
                 f"{summary['to_ask']} to ask, estimate ${summary['estimate']:.4f}")
    logging.info(f"check: {summary['judged_pairs']} judged pairs skipped, "
                 f"{summary['unusable_urls']} urls not usable")
    for expert in sorted(summary["cannot_check"]):
        logging.info(f"check: cannot check {expert}: {summary['cannot_check'][expert]}")
    for band in BANDS:
        for expert in sorted(summary["per_band_expert"][band]):
            logging.info(f"check: {band} {expert}: {summary['per_band_expert'][band][expert]}")


def run_check_unjudged(pool: ConnectionPool, mistral_client, openrouter_client,
                       profiles: dict, args) -> int:
    """Choose the pairs, store them before the first call, ask them, then report."""

    _, error = check_month(pool, expire_holds=not args.dry_run)
    if error:
        if not args.dry_run:
            logging.error(error)
            return 1
        logging.warning(f"a real run would stop here: {error}")

    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1
    version = jev_version(profiles, question, JEV_MODEL)

    cases, error = load_answer_key(pool)
    if error:
        logging.error(error)
        return 1
    sample, _short = sample_cases(cases, args.per_expert, args.seed)
    entries, error = load_jev_entries(pool, sample, version)
    if error:
        logging.error(error)
        return 1
    usable, error = load_usable_urls(pool)
    if error:
        logging.error(error)
        return 1
    fit_fields, error = load_fit_fields(profiles)
    if error:
        logging.error(error)
        return 1

    judged = {case["url"]: case.get("judged") or {} for case in sample}
    plan = plan_pairs(entries, judged, usable, check_settings(args, fit_fields))

    stored, error = load_check_pairs(pool, version, args.check_seed)
    if error:
        logging.error(error)
        return 1
    pairs = stored or plan["pairs"]

    if args.dry_run:
        summary, error = dry_run_summary(pool, pairs, fit_fields, plan if not stored else None)
        if error:
            logging.error(error)
            return 1
        log_dry_run(summary)
        return 0

    if stored:
        logging.info(f"check: {len(stored)} stored pairs reused")
    else:
        _, error = save_check_pairs(pool, pairs, version, args.check_seed)
        if error:
            logging.error(error)
            return 1
        logging.info(f"check: {len(pairs)} pairs stored before the first call")

    stats, error = run_checks(pool, mistral_client, openrouter_client, pairs,
                              args.workers, args.max_cost)
    if error:
        logging.error(error)
        return 1

    report, error = build_report_from_db(pool, pairs)
    if error:
        logging.error(error)
        return 1
    logging.info(format_check_report(report))
    wrong, error = write_wrong_pairs(MATCH_CHECK_WRONG_PATH, report["wrong"])
    if error:
        logging.error(error)
        return 1

    logging.info(f"check: asked {stats['asked']}, failed {stats['failed']}, "
                 f"cost ${stats['cost']:.4f}, wrong pairs {wrong}")
    for line in error_kinds([error_kind(error) for error in stats["errors"]]):
        logging.info(f"check: {line}")
    if stats["stopped_early"]:
        reason = "at the cost limit"
        if stats.get("stopped_by") == "month":
            reason = "at the monthly stop amount"
        logging.info(f"check: stopped early {reason}, run again with the same check seed")
    return 0


def run_check_report(pool: ConnectionPool, profiles: dict, args) -> int:
    """Print the report of a stored check again. Nothing is called and nothing is paid."""

    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1
    version = jev_version(profiles, question, JEV_MODEL)

    pairs, error = load_check_pairs(pool, version, args.check_seed)
    if error:
        logging.error(error)
        return 1
    logging.info(f"check: sample seed {args.seed}, check seed {args.check_seed}, "
                 f"{len(pairs)} stored pairs")
    if not pairs:
        return 0

    report, error = build_report_from_db(pool, pairs)
    if error:
        logging.error(error)
        return 1
    logging.info(format_check_report(report))
    wrong, error = write_wrong_pairs(MATCH_CHECK_WRONG_PATH, report["wrong"])
    if error:
        logging.error(error)
        return 1
    logging.info(f"check: {len(pairs)} stored pairs, wrong pairs {wrong}")
    return 0
