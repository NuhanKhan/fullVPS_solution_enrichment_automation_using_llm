"""Screen sheet rows with worker threads under the run's and the month's cost limits."""

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from openai import OpenAI
from psycopg_pool import ConnectionPool

from enrichment.budget import MonthBudget
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    ESTIMATED_COST_PER_SCREENING,
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    SCREENING_DIR,
    SCREENING_MAX_TOKENS,
    SCREENING_MODEL,
)
from enrichment.llm import chat, parse_json_response
from enrichment.prompt_template import load_prompt
from enrichment.runner import CostGate
from enrichment.screening import (
    CASE_FIELDS,
    build_messages,
    clean_result,
    result_flags,
    screening_version,
)
from enrichment.screening_store import load_screened_links, save_screening
from enrichment.store import record_tool_cost

SYSTEM_PROMPT = "system"
CATEGORY_NAME = re.compile(r"^[a-z0-9_]+$")


def load_screening_prompts(category: str) -> tuple[dict | None, str | None]:
    """The shared prompt and one category's guidance, with their common version."""

    if not CATEGORY_NAME.match(category) or category == SYSTEM_PROMPT:
        return None, f"prompt: {category!r} is not a screening category"
    system, error = load_prompt(os.path.join(SCREENING_DIR, f"{SYSTEM_PROMPT}.txt"))
    if error:
        return None, f"prompt: {error}"
    guidance, error = load_prompt(os.path.join(SCREENING_DIR, f"{category}.txt"))
    if error:
        return None, f"prompt: {error}"
    system = system.strip()
    guidance = guidance.strip()
    version = screening_version(system, guidance, SCREENING_MODEL)
    return {"system": system, "category": guidance, "version": version}, None


def row_link(row: dict) -> str:
    return str(row["Radar Link"]).strip()


def kept_row(row: dict) -> dict:
    """What is stored of the sheet row: the fields that were sent, the row number and the PDF link."""

    kept = {field: row.get(field, "") for field in CASE_FIELDS}
    kept["row_index"] = row["row_index"]
    kept[COMPLAINT_LINK_COLUMN] = row.get(COMPLAINT_LINK_COLUMN, "")
    return kept


def plan_screening(pool: ConnectionPool, category: str, version: str,
                   rows: list[dict]) -> tuple[dict | None, str | None]:
    """What a run would ask and roughly cost. Nothing is called and nothing is stored."""

    done, error = load_screened_links(pool, category, version)
    if error:
        return None, error
    stored = sum(1 for row in rows if row_link(row) in done)
    to_ask = len(rows) - stored
    return {"rows": len(rows), "stored": stored, "to_ask": to_ask,
            "estimate": to_ask * ESTIMATED_COST_PER_SCREENING}, None


def screen_row(client: OpenAI, prompts: dict, row: dict) -> tuple[dict | None, float, str | None]:
    """One paid call for one row. Returns (entry, cost, None) or (None, cost, error).

    An answer that came back but is malformed is an entry with status held, not an error: it was
    paid for, and a person reads it.
    """

    started = time.monotonic()
    content, cost, meta, error = chat(
        client, SCREENING_MODEL, build_messages(prompts["system"], prompts["category"], row),
        json_mode=True, provider=EXTRACT_PROVIDER, provider_names=EXTRACT_PROVIDER_NAMES,
        max_tokens=SCREENING_MAX_TOKENS,
    )
    if error:
        return None, cost, f"llm: {error}"

    result = None
    data, problem = parse_json_response(content)
    if problem:
        problem = f"parse: {problem}"
    else:
        result, problem = clean_result(data, row)

    return {
        "radar_link": row_link(row),
        "version": prompts["version"],
        "status": "held" if problem else "ok",
        "kind": row.get("kind"),
        "row": kept_row(row),
        "result": result,
        "flags": [] if problem else result_flags(result, row),
        "raw_reply": content if problem else None,
        "error": problem,
        "cost": cost,
        "provider": meta["provider"],
        "tokens_in": meta["tokens_in"],
        "tokens_out": meta["tokens_out"],
        "tokens_reasoning": meta["tokens_reasoning"],
        "seconds": time.monotonic() - started,
    }, cost, None


def run_screening(pool: ConnectionPool, client: OpenAI, prompts: dict, category: str, rows: list[dict],
                  workers: int, max_cost: float) -> tuple[dict | None, str | None]:
    """Screen every row this prompt version has not answered yet. Each result is saved at once.

    The limit counts the calls in flight, at the estimate until a real average is higher, so the
    workers together stay near max_cost.
    """

    done, error = load_screened_links(pool, category, prompts["version"])
    if error:
        return None, error
    waiting = [row for row in rows if row_link(row) not in done]

    month = MonthBudget(pool)
    gate = CostGate(max_cost, month)
    lock = threading.Lock()
    state = {"next": 0, "in_flight": 0, "finished": 0, "asked": 0, "held": 0, "failures": 0, "errors": []}

    def claim() -> dict | None:
        with lock:
            if state["next"] >= len(waiting):
                return None
            each = ESTIMATED_COST_PER_SCREENING
            if state["finished"]:
                each = max(each, gate.total() / state["finished"])
            if gate.reached(gate.total() + (state["in_flight"] + 1) * each):
                return None
            row = waiting[state["next"]]
            state["next"] += 1
            state["in_flight"] += 1
            return row

    def worker() -> None:
        while True:
            row = claim()
            if row is None:
                return

            reservation, budget_error = month.reserve(ESTIMATED_COST_PER_SCREENING, "screening")
            if budget_error:
                with lock:
                    state["in_flight"] -= 1
                    state["errors"].append(budget_error)
                return

            entry, cost, problem = screen_row(client, prompts, row)
            problems = [problem] if problem else []
            _recorded, record_error = record_tool_cost(pool, "screening", cost, problem is None,
                                                       reservation=reservation)
            if record_error:
                month.settle(reservation, recorded=False)
                problems.append(record_error)
            saved = False
            if entry is not None:
                saved, save_error = save_screening(pool, {**entry, "category": category})
                if save_error:
                    problems.append(save_error)

            with lock:
                gate.add(cost)
                state["in_flight"] -= 1
                state["finished"] += 1
                state["errors"].extend(problems)
                if saved:
                    state["asked"] += 1
                    state["held"] += entry["status"] == "held"
                else:
                    state["failures"] += 1
            for text in problems:
                logging.warning(f"row {row['row_index']}: {text}")

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screening") as executor:
        futures = [executor.submit(worker) for _ in range(workers)]
        for future in futures:
            future.result()

    return {
        "rows": len(rows),
        "stored": len(rows) - len(waiting),
        "asked": state["asked"],
        "held": state["held"],
        "failures": state["failures"],
        "cost": round(gate.total(), 6),
        "stopped_early": state["finished"] < len(waiting),
        "stopped_by": gate.stopped_by or month.stopped_by,
        "errors": state["errors"],
    }, None
