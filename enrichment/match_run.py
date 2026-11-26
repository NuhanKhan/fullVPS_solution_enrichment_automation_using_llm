import csv
import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from psycopg_pool import ConnectionPool

from enrichment.budget import MonthBudget, check_month
from enrichment.config import MATCH_APART, MATCH_MISSES_PATTERN
from enrichment.match_baseline import MIN_SCORE, TOP, predict
from enrichment.match_eval import evaluate, format_report
from enrichment.matchmaker import empty_dropped
from enrichment.runner import CostGate
from enrichment.store import load_match, load_reading, record_tool_cost, save_match

MISSES_HEADER = ("case", "expert", "judged_fit", "predicted_fit", "position", "reason", "summary")


def case_id(url: str) -> str:
    """A short id for a complaint, so a log or a CSV line never needs the url itself."""

    return hashlib.sha256(url.encode()).hexdigest()[:12]


def load_readings(pool: ConnectionPool, cases: list[dict],
                  version: str) -> tuple[dict | None, str | None]:
    """The stored reading of every case, by url. A case without one is simply absent."""

    readings = {}
    for case in cases:
        entry, error = load_reading(pool, case["url"], version)
        if error:
            return None, error
        if entry is not None:
            readings[case["url"]] = entry.get("reading") or {}
    return readings, None


def reader_cases(cases: list[dict], readings: dict) -> list[dict]:
    """Cases with a stored reading, each carrying the reading's summary. The rest are left out.

    Only the summary travels with the case; the reading's attorneys and case data stay in the
    store. A reading with no usable summary is not sent either.
    """

    result = []
    for case in cases:
        reading = readings.get(case["url"])
        if not isinstance(reading, dict):
            continue
        summary = reading.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            continue
        result.append({**case, "reader_summary": summary})
    return result


def add_dropped(total: dict, dropped: dict) -> dict:
    for name in total:
        total[name] += dropped.get(name, 0)
    return total


def dry_run_counts(pool: ConnectionPool, sample: list[dict], version: str,
                   estimate_per_case: float,
                   short_experts: dict | None = None) -> tuple[dict | None, str | None]:
    """Count the cases, the stored answers and the estimate. Nothing is called."""

    stored = 0
    for case in sample:
        entry, error = load_match(pool, case["url"], version)
        if error:
            return None, error
        if entry is not None:
            stored += 1

    to_ask = len(sample) - stored
    return {
        "dry_run": True,
        "cases": len(sample),
        "stored": stored,
        "to_ask": to_ask,
        "estimate": to_ask * estimate_per_case,
        "short_experts": short_experts or {},
    }, None


def reserve(gate: CostGate, state: dict, lock: threading.Lock) -> bool:
    """Count this worker as in flight, unless max_cost says the run is done."""

    with lock:
        average = 0.0
        if state["processed"] > 0:
            average = state["spent"] / state["processed"]
        projected = gate.total() + state["in_flight"] * average
        if gate.reached(projected):
            return False
        state["in_flight"] += 1
        return True


def store_entry(case: dict, version: str, matches: list[dict], dropped: dict, cost: float,
                meta: dict, seconds: float, raw: dict | None) -> dict:
    return {
        "url": case["url"],
        "version": version,
        "matches": matches,
        "dropped": dropped,
        "cost": cost,
        "provider": meta.get("provider", ""),
        "tokens_in": meta.get("tokens_in", 0),
        "tokens_out": meta.get("tokens_out", 0),
        "tokens_reasoning": meta.get("tokens_reasoning", 0),
        "seconds": seconds,
        "raw": raw,
    }


def run_cases(pool: ConnectionPool, engine, sample: list[dict],
              workers: int, max_cost: float | None) -> tuple[dict | None, str | None]:
    """Ask every case not already stored, with worker threads and a shared cost limit.

    The engine supplies the version, the paid call, and how to read predictions and unknown
    experts back from a stored entry. A finished answer is stored at once, so a stopped run
    continues for free. A failed call is not stored. Returns (stats, None) or (None, error)
    when the database stops the run.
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
        "failed_calls": 0,
        "store_errors": 0,
        "in_flight": 0,
        "spent": 0.0,
        "seconds": 0.0,
        "predictions": {},
        "unknown": {},
        "dropped": empty_dropped(),
        "errors": [],
    }

    def worker() -> None:
        while True:
            if not reserve(gate, state, lock):
                return

            with lock:
                index = state["next"]
                state["next"] += 1

            if index >= len(sample):
                with lock:
                    state["in_flight"] -= 1
                return

            case = sample[index]
            entry, error = load_match(pool, case["url"], engine.version)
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
                    state["predictions"][case["url"]] = engine.predictions(entry)
                    state["unknown"][case["url"]] = engine.unknown(entry)
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    add_dropped(state["dropped"], entry["dropped"] or empty_dropped())
                continue

            reservation, budget_error = month.reserve(engine.estimated_cost,
                                                      f"matchmaker {engine.name}")
            if budget_error:
                with lock:
                    state["errors"].append(budget_error)
                    state["in_flight"] -= 1
                return

            started = time.monotonic()
            matches, cost, meta, error = engine.ask(case)
            seconds = time.monotonic() - started
            _recorded, record_error = record_tool_cost(
                pool, f"matchmaker {engine.name}", cost, error is None, reservation=reservation,
            )
            if record_error:
                month.settle(reservation, recorded=False)
                with lock:
                    state["store_errors"] += 1
                    state["errors"].append(record_error)

            if error:
                with lock:
                    state["failures"] += 1
                    state["failed_calls"] += 1
                    state["processed"] += 1
                    state["in_flight"] -= 1
                    state["spent"] += cost
                    state["seconds"] += seconds
                    state["errors"].append(error)
                gate.add(cost)
                continue

            dropped = meta.get("dropped") or empty_dropped()
            raw = meta.get("raw")
            _saved, save_error = save_match(
                pool, store_entry(case, engine.version, matches, dropped, cost, meta, seconds, raw)
            )

            with lock:
                state["asked"] += 1
                state["predictions"][case["url"]] = engine.predictions({"matches": matches, "raw": raw})
                state["unknown"][case["url"]] = engine.unknown({"matches": matches, "raw": raw})
                state["processed"] += 1
                state["in_flight"] -= 1
                state["spent"] += cost
                state["seconds"] += seconds
                add_dropped(state["dropped"], dropped)
                if save_error:
                    state["store_errors"] += 1
                    state["errors"].append(save_error)
            gate.add(cost)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="match") as executor:
        futures = [executor.submit(worker) for _ in range(workers)]
        for future in futures:
            future.result()

    cases = len(sample)
    called = state["asked"] + state["failed_calls"]
    stats = {
        "cases": cases,
        "asked": state["asked"],
        "stored": state["stored"],
        "failures": state["failures"],
        "store_errors": state["store_errors"],
        "cost": round(state["spent"], 6),
        "seconds": round(state["seconds"], 3),
        "cost_per_case": state["spent"] / called if called else None,
        "seconds_per_case": state["seconds"] / called if called else None,
        "dropped": state["dropped"],
        "stopped_early": state["next"] < cases,
        "stopped_by": gate.stopped_by or month.stopped_by,
        "errors": state["errors"],
        "predictions": state["predictions"],
        "unknown": state["unknown"],
    }
    return stats, None


def evaluate_both(sample: list[dict], ai_predictions: dict[str, list[dict]],
                  profiles: dict,
                  unknown: dict[str, list[str]] | None = None,
                  apart: dict = MATCH_APART) -> tuple[dict, dict]:
    """Score the AI and the free baseline on exactly the same cases.

    An apart expert is skipped when a rank position is counted, for both lists.
    """

    baseline_predictions = {
        case["url"]: predict(case, profiles, MIN_SCORE, TOP) for case in sample
    }
    return (
        evaluate(sample, ai_predictions, unknown, apart),
        evaluate(sample, baseline_predictions, apart=apart),
    )


def wrong_pair(judged_fit: str, predicted_fit: str | None) -> bool:
    """A pair that hurts a rate: a missed fit, a wrong match, or a strong fit called only possible."""

    if predicted_fit is None:
        return judged_fit in ("strong_fit", "possible_fit")
    if judged_fit == "not_fit":
        return True
    if judged_fit == "strong_fit" and predicted_fit == "possible_fit":
        return True
    return False


def write_misses(path: str, sample: list[dict], ai_predictions: dict[str, list[dict]],
                 unknown: dict[str, list[str]] | None = None) -> tuple[int | None, str | None]:
    """Write one line per judged pair that went wrong. Returns (lines, None) or (None, error).

    An expert the engine could not score for a case is unknown, not wrong.
    """

    rows = []
    for case in sample:
        judged = case.get("judged") or {}
        predicted = ai_predictions.get(case["url"], [])
        positions = {entry["expert"]: (position, entry) for position, entry in enumerate(predicted)}

        unscored = (unknown or {}).get(case["url"], [])

        for expert, judged_fit in judged.items():
            if expert in unscored:
                continue
            if expert in positions:
                position, entry = positions[expert]
                predicted_fit = entry.get("fit", "")
                reason = entry.get("reason", "")
                shown_position = str(position + 1)
            else:
                predicted_fit = None
                reason = ""
                shown_position = ""

            if not wrong_pair(judged_fit, predicted_fit):
                continue

            rows.append([
                case_id(case["url"]),
                expert,
                judged_fit,
                predicted_fit or "",
                shown_position,
                reason,
                case.get("summary", ""),
            ])

    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(MISSES_HEADER)
            writer.writerows(rows)
    except OSError as exc:
        return None, f"misses: write {path}: {exc}"

    return len(rows), None


def error_kinds(errors: list[str]) -> list[str]:
    """The failures by kind, most frequent first, as "2 x llm: ..."."""

    counts = {}
    for error in errors:
        counts[error] = counts.get(error, 0) + 1
    lines = []
    for error, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"{count} x {error}")
    return lines


def format_run_report(ai_result: dict, baseline_result: dict, stats: dict) -> str:
    """Both reports one under the other, then the run's cost, time, failures and dropped counts."""

    dropped = stats["dropped"]
    cost_per_case = "no cases" if stats["cost_per_case"] is None else f"${stats['cost_per_case']:.4f}"
    seconds_per_case = (
        "no cases" if stats["seconds_per_case"] is None else f"{stats['seconds_per_case']:.2f}"
    )
    lines = [
        "AI matchmaker:",
        format_report(ai_result),
        "Baseline:",
        format_report(baseline_result),
        (
            f"cases {stats['cases']}, asked {stats['asked']}, stored {stats['stored']}, "
            f"failures {stats['failures']}, store errors {stats['store_errors']}"
        ),
        (
            f"cost ${stats['cost']:.4f}, cost per case {cost_per_case}, "
            f"seconds per case {seconds_per_case}"
        ),
        (
            f"dropped unknown_expert {dropped['unknown_expert']}, "
            f"bad_fit {dropped['bad_fit']}, repeated {dropped['repeated']}"
        ),
    ]
    lines.append(f"{len(stats['predictions'])} of {stats['cases']} cases answered; only those are in the rates")
    lines.extend(error_kinds(stats["errors"]))
    if stats["stopped_early"]:
        reason = "at the cost limit"
        if stats.get("stopped_by") == "month":
            reason = "at the monthly stop amount"
        lines.append(f"stopped early {reason}")
    return "\n".join(lines)


def run_ai_eval(pool: ConnectionPool, engine, profiles: dict,
                sample: list[dict], workers: int, max_cost: float | None,
                dry_run: bool = False, short_experts: dict | None = None,
                misses_path: str | None = None) -> tuple[dict | None, str | None]:
    """Dry run or full evaluation with one engine. Returns (result, None) or (None, error)."""

    _, error = check_month(pool, expire_holds=not dry_run)
    if error:
        if not dry_run:
            return None, error
        logging.warning(f"a real run would stop here: {error}")

    if dry_run:
        return dry_run_counts(pool, sample, engine.version, engine.estimated_cost, short_experts)

    stats, error = run_cases(pool, engine, sample, workers, max_cost)
    if error:
        return None, error

    # A case that failed or was never asked is unknown, not wrong, so it is in no rate
    answered = [case for case in sample if case["url"] in stats["predictions"]]
    ai_result, baseline_result = evaluate_both(
        answered, stats["predictions"], profiles, stats["unknown"],
        apart=getattr(engine, "apart", MATCH_APART),
    )
    path = misses_path or MATCH_MISSES_PATTERN.format(engine=engine.name)
    misses, error = write_misses(path, answered, stats["predictions"], stats["unknown"])
    if error:
        return None, error

    stats["misses"] = misses
    report = format_run_report(ai_result, baseline_result, stats)
    logging.info(report)
    return {"ai": ai_result, "baseline": baseline_result, "stats": stats, "report": report}, None
