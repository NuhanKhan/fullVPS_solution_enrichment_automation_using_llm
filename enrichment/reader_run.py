import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from mistralai.client import Mistral
from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment.answer_key import load_answer_key
from enrichment.budget import MonthBudget, check_month
from enrichment.config import ESTIMATED_COST_PER_READING, JEV_MODEL
from enrichment.jev_match import jev_version, load_jev_question
from enrichment.match_run import error_kinds
from enrichment.match_sample import sample_cases
from enrichment.match_thresholds import load_jev_entries
from enrichment.pipeline import error_kind, get_text
from enrichment.reader import load_reader_prompt, read_case, reader_version
from enrichment.runner import CostGate
from enrichment.store import (
    load_reading,
    load_usable_urls,
    record_tool_cost,
    save_reading,
)


def case_order(seed: int, url: str) -> str:
    """The same seed and url always give the same place in the order, whatever the sample order."""

    return hashlib.sha256(f"{seed}{url}".encode()).hexdigest()


def pick_cases(cases: list[dict], answered: set, usable: set, seed: int,
               limit: int | None = None) -> list[dict]:
    """Cases the matchmaker answered whose text is free, in a seeded order, cut at limit.

    The order is taken before the cut, so a smaller limit is always the first part of a larger one.
    """

    candidates = []
    for case in cases:
        url = case["url"]
        if url not in answered or url not in usable:
            continue
        candidates.append((case_order(seed, url), case))
    candidates.sort(key=lambda item: item[0])

    picked = [case for _digest, case in candidates]
    if limit is None:
        return picked
    return picked[:limit]


def dry_run_summary(pool: ConnectionPool, cases: list[dict],
                    version: str) -> tuple[dict | None, str | None]:
    """What a read would ask and roughly cost. Nothing is called and nothing is stored."""

    stored = 0
    for case in cases:
        entry, error = load_reading(pool, case["url"], version)
        if error:
            return None, error
        if entry is not None:
            stored += 1

    to_ask = len(cases) - stored
    return {
        "cases": len(cases),
        "stored": stored,
        "to_ask": to_ask,
        "estimate": to_ask * ESTIMATED_COST_PER_READING,
    }, None


def reserve(gate: CostGate, state: dict, lock: threading.Lock) -> bool:
    """Count this worker as in flight, unless max_cost says the read is done."""

    with lock:
        average = 0.0
        if state["processed"] > 0:
            average = state["spent"] / state["processed"]
        projected = gate.total() + state["in_flight"] * average
        if gate.reached(projected):
            return False
        state["in_flight"] += 1
        return True


def reading_entry(case: dict, version: str, reading: dict, cost: float, meta: dict,
                  seconds: float, source: str | None) -> dict:
    return {
        "url": case["url"],
        "version": version,
        "reading": reading,
        "cost": cost,
        "provider": meta.get("provider", ""),
        "tokens_in": meta.get("tokens_in", 0),
        "tokens_out": meta.get("tokens_out", 0),
        "tokens_reasoning": meta.get("tokens_reasoning", 0),
        "seconds": seconds,
        "source": source,
    }


def run_reads(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI,
              template: str, version: str, cases: list[dict],
              workers: int, max_cost: float | None) -> tuple[dict | None, str | None]:
    """Read every case not stored yet, with worker threads and one shared cost limit.

    The text comes through pipeline.get_text, so a stored OCR text costs nothing and a scan is
    paid for once. A finished reading is stored at once, so a stopped run continues for free. A
    failed call and a failed PDF are not stored. Returns (stats, None) or (None, error) only when
    the database itself stops the read.
    """

    month = MonthBudget(pool)
    gate = CostGate(max_cost, month)
    lock = threading.Lock()
    state = {
        "next": 0,
        "processed": 0,
        "asked": 0,
        "stored": 0,
        "failures": 0,
        "in_flight": 0,
        "spent": 0.0,
        "seconds": 0.0,
        "errors": [],
    }

    def worker() -> None:
        while True:
            if not reserve(gate, state, lock):
                return

            with lock:
                index = state["next"]
                state["next"] += 1

            if index >= len(cases):
                with lock:
                    state["in_flight"] -= 1
                return

            case = cases[index]
            entry, error = load_reading(pool, case["url"], version)
            if error:
                with lock:
                    state["failures"] += 1
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["errors"].append(error)
                continue

            if entry is not None:
                with lock:
                    state["stored"] += 1
                    state["processed"] += 1
                    state["in_flight"] -= 1
                continue

            pdf = get_text(pool, mistral_client, index + 1, case["url"], month=month)
            _recorded, record_error = record_tool_cost(
                pool, "reader ocr", pdf["cost"], pdf["error"] is None,
                reservation=pdf.get("reservation"),
            )
            if record_error:
                month.settle(pdf.get("reservation"), recorded=False)
                with lock:
                    state["errors"].append(record_error)
            if pdf["error"]:
                with lock:
                    state["failures"] += 1
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["spent"] += pdf["cost"]
                    state["errors"].append(pdf["error"])
                gate.add(pdf["cost"])
                continue
            if month.stopped:
                with lock:
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["spent"] += pdf["cost"]
                gate.add(pdf["cost"])
                return

            reservation, budget_error = month.reserve(ESTIMATED_COST_PER_READING, "reader")
            if budget_error:
                with lock:
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["spent"] += pdf["cost"]
                    state["errors"].append(budget_error)
                gate.add(pdf["cost"])
                return

            started = time.monotonic()
            reading, cost, meta, error = read_case(openrouter_client, template, pdf["text"])
            seconds = time.monotonic() - started
            _recorded, record_error = record_tool_cost(
                pool, "reader", cost, error is None, reservation=reservation,
            )
            if record_error:
                month.settle(reservation, recorded=False)
                with lock:
                    state["errors"].append(record_error)

            if error:
                with lock:
                    state["failures"] += 1
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["spent"] += cost + pdf["cost"]
                    state["seconds"] += seconds
                    state["errors"].append(error)
                gate.add(cost + pdf["cost"])
                continue

            _saved, save_error = save_reading(
                pool, reading_entry(case, version, reading, cost, meta, seconds, pdf["source"])
            )

            with lock:
                state["asked"] += 1
                state["processed"] += 1
                state["in_flight"] -= 1
                state["spent"] += cost + pdf["cost"]
                state["seconds"] += seconds
                if save_error:
                    state["errors"].append(save_error)
            gate.add(cost + pdf["cost"])

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reader") as executor:
        futures = [executor.submit(worker) for _ in range(workers)]
        for future in futures:
            future.result()

    return {
        "cases": len(cases),
        "asked": state["asked"],
        "stored": state["stored"],
        "failures": state["failures"],
        "cost": round(state["spent"], 6),
        "seconds": round(state["seconds"], 3),
        "stopped_early": state["next"] < len(cases),
        "stopped_by": gate.stopped_by or month.stopped_by,
        "errors": state["errors"],
    }, None


def format_run_report(stats: dict) -> str:
    """Counts, then the failures by kind. Never a url, a name, a link or a summary."""

    lines = [
        (
            f"read: {stats['cases']} cases, asked {stats['asked']}, stored {stats['stored']}, "
            f"failures {stats['failures']}, cost ${stats['cost']:.4f}"
        )
    ]
    for line in error_kinds([error_kind(error) for error in stats["errors"]]):
        lines.append(f"read: {line}")
    if stats["stopped_early"]:
        reason = "at the cost limit"
        if stats.get("stopped_by") == "month":
            reason = "at the monthly stop amount"
        lines.append(f"read: stopped early {reason}, run again to continue")
    return "\n".join(lines)


def log_dry_run(summary: dict) -> None:
    """Counts only, never a url or a summary."""

    logging.info(f"read: {summary['cases']} cases, {summary['stored']} already read, "
                 f"{summary['to_ask']} to read, estimate ${summary['estimate']:.4f}")


def run_read(pool: ConnectionPool, mistral_client: Mistral, openrouter_client: OpenAI,
             profiles: dict, args) -> int:
    """Pick the sample, read what is not stored yet, then report. Returns the exit status."""

    _, error = check_month(pool, expire_holds=not args.dry_run)
    if error:
        if not args.dry_run:
            logging.error(error)
            return 1
        logging.warning(f"a real run would stop here: {error}")

    template, error = load_reader_prompt()
    if error:
        logging.error(error)
        return 1
    version = reader_version(template)

    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1

    cases, error = load_answer_key(pool)
    if error:
        logging.error(error)
        return 1

    sample, _short = sample_cases(cases, args.per_expert, args.seed)
    answered, error = load_jev_entries(pool, sample, jev_version(profiles, question, JEV_MODEL))
    if error:
        logging.error(error)
        return 1
    usable, error = load_usable_urls(pool)
    if error:
        logging.error(error)
        return 1

    picked = pick_cases(sample, set(answered), usable, args.seed, args.limit)

    if args.dry_run:
        summary, error = dry_run_summary(pool, picked, version)
        if error:
            logging.error(error)
            return 1
        log_dry_run(summary)
        return 0

    stats, error = run_reads(pool, mistral_client, openrouter_client, template, version, picked,
                             args.workers, args.max_cost)
    if error:
        logging.error(error)
        return 1
    logging.info(format_run_report(stats))
    return 0
