"""A match run: read a whole tab of unsorted complaints, let Jev pick the experts, run their prompts.

The run is a normal run whose expert is MATCH_RUN_EXPERT. It uses the same job queue, the same
cost limit, the same resume and retry, and the same export as an expert run. Only the row worker
is different: one complaint is read once, matched once, and then the prompts of the experts that
fit are run.
"""

import logging
from collections.abc import Callable

import psycopg
from psycopg_pool import ConnectionPool

from enrichment import runner
from enrichment.ask_experts import experts_to_ask
from enrichment.budget import check_month
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    ESTIMATED_COST_PER_HUBSPOT_MATCH,
    ESTIMATED_COST_PER_JEV_MATCH,
    ESTIMATED_COST_PER_MATCH_ROW,
    ESTIMATED_COST_PER_READING,
    ESTIMATED_LLM_COST_PER_ROW,
    HUBSPOT_FIT_THRESHOLD,
    JEV_FIT_THRESHOLD,
    JEV_MAX_MATCHES,
    JEV_MODEL,
    JEV_STRONG_THRESHOLD,
    MATCH_LEFT_OUT,
    MATCH_RUN_EXPERT,
    NON_PDF_HOSTS,
    OPENROUTER_API_KEY,
    SCREENED_EXPERTS_KEY,
    SCREENED_SPECIALTY_KEY,
)
from enrichment.decisions import get_decisions_session
from enrichment.expert_profiles import DEFAULT_PROFILES_PATH, load_profiles
from enrichment.fit_field import fit_is_missing
from enrichment.hubspot_profiles import pool_profiles
from enrichment.jev_match import JevEngine, jev_version, load_jev_question
from enrichment.job_queue import add_jobs, create_run, queued_jobs, requeue_working
from enrichment.match_row import NO_EXPERT, process_match_row, written_from_reading
from enrichment.pipeline import (
    cleared_run_error,
    load_prompts,
    prepare_sheet,
    resume_details,
)
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.run_lock import acquire_run_lock, release_run_lock
from enrichment.run_plan import is_non_pdf_link, lookup_still_owed
from enrichment.screening_staff import load_screened_cases
from enrichment.screening_store import load_usable_experts
from enrichment.store import (
    load_extracts_of_urls,
    load_matches_of_urls,
    load_readings_of_urls,
)

# The plan summary keeps the run's counts and the estimate on one line each.
PLAN_KEYS = (
    "complaints",
    "no pdf",
    "repeats",
    "readings saved",
    "matches saved",
    "to read",
    "to match",
    "answers saved",
    "answers to buy",
    "lookups owed",
    "answers with an older prompt",
)

MAX_REPEAT_ROWS_IN_LOG = 20


def load_match_setup(profiles_path: str = DEFAULT_PROFILES_PATH,
                     left_out: tuple = MATCH_LEFT_OUT) -> tuple[dict | None, str | None]:
    """Everything a match run reads from disk before it starts: profiles, question, reader, prompts.

    A profile without a prompt file, or a prompt that cannot load, is an error naming the expert,
    and it comes before any sheet read or run is created. An expert in left_out keeps its prompts,
    so it can still be a file's home expert, but has no place in the matchmaker's ranking.
    Returns (setup, None) or (None, error).
    """

    profiles, error = load_profiles(profiles_path)
    if error:
        return (None, error)

    question, error = load_jev_question()
    if error:
        return (None, error)

    template, error = load_reader_prompt()
    if error:
        return (None, error)

    reader = {"template": template, "version": reader_version(template)}

    prompts_by_expert = {}
    for expert in profiles:
        prompts, error = load_prompts(expert)
        if error:
            return (None, f"prompt: {expert}: {error}")
        prompts_by_expert[expert] = prompts

    ranked = {}
    for expert, profile in profiles.items():
        if expert not in left_out:
            ranked[expert] = profile
    profiles = ranked

    setup = {
        "profiles": profiles,
        "question": question,
        "reader": reader,
        "prompts_by_expert": prompts_by_expert,
        "jev_version": jev_version(profiles, question, JEV_MODEL, reader["version"]),
    }
    return (setup, None)


def load_hubspot_setup(pool: ConnectionPool,
                       profiles_path: str = DEFAULT_PROFILES_PATH) -> tuple[dict | None, str | None]:
    """The setup of a screened sheet: the experts are the HubSpot experts we may use, nobody else.

    An expert with a prompt is matched by the written profile and then asked with that prompt. The
    others are matched by title and bio, and their rows are written from the neutral reading. No prompt
    checks them, so only a strong match counts, or a possible one that the screening named too: on 220
    judged not-fits that named 2% instead of 32% (2026-12-24).
    """

    setup, error = load_match_setup(profiles_path)
    if error:
        return (None, error)
    experts, error = load_usable_experts(pool)
    if error:
        return (None, error)
    if not experts:
        return (None, "hubspot: no experts in the HubSpot copy, run hubspot_tool.py copy first")

    profiles, from_reading = pool_profiles(experts, setup["profiles"])
    prompts_by_expert = dict(setup["prompts_by_expert"])
    shared = next(iter(prompts_by_expert.values()))
    for name in [*from_reading, NO_EXPERT]:
        prompts_by_expert[name] = {
            "from_reading": True,
            "lookup_system": shared["lookup_system"],
            "lookup_user": shared["lookup_user"],
            "lookup_rule": {"all_named": True},
        }
    logging.info(f"{len(profiles)} HubSpot experts in the matchmaker, {len(from_reading)} by title and bio")
    return ({
        **setup,
        "profiles": profiles,
        "prompts_by_expert": prompts_by_expert,
        "jev_version": jev_version(profiles, setup["question"], JEV_MODEL, setup["reader"]["version"]),
        "fit_threshold": HUBSPOT_FIT_THRESHOLD,
        "estimated_match_cost": ESTIMATED_COST_PER_HUBSPOT_MATCH,
        "strong_only": frozenset(from_reading),
    }, None)


def load_setup_for(pool: ConnectionPool, screened: str | None,
                   profiles_path: str) -> tuple[dict | None, str | None]:
    if screened:
        return load_hubspot_setup(pool, profiles_path)
    return load_match_setup(profiles_path)


def keep_screened(pool: ConnectionPool, category: str, selected: list[dict], decision: str,
                  cases: str) -> tuple[list[dict] | None, str | None]:
    """Only the rows whose case the screening gave this decision, by whether an expert of ours covers it.

    cases is "covered", "uncovered" or "all". Each row kept carries the experts who cover it and the
    expert it needs, so both are known whenever the row is worked on.
    """

    screened, error = load_screened_cases(pool, category, decision)
    if error:
        return (None, error)
    kept = []
    for row in selected:
        case = screened.get(str(row.get("Radar Link", "")).strip())
        if case is None:
            continue
        if cases == "all" or (cases == "covered") == bool(case["experts"]):
            kept.append({**row, SCREENED_EXPERTS_KEY: case["experts"], SCREENED_SPECIALTY_KEY: case["specialty"]})
    which = "" if cases == "all" else f"{cases} by our experts"
    if not kept:
        return (None, f"match: no screened {decision} case of {category} in this tab is {which or 'there'}")
    logging.info(f"screened {category}: {len(kept)} of {len(selected)} rows are {decision} and {cases}")
    return (kept, None)


def home_expert_error(setup: dict, home_expert: str | None) -> str | None:
    """A home expert must be an expert whose prompts are loaded."""

    if home_expert and home_expert not in setup["prompts_by_expert"]:
        return f"match: home expert {home_expert} has no prompt file in prompts/experts"
    return None


def make_engine(setup: dict, session) -> JevEngine:
    """The Jev engine in reader mode, at the config's thresholds and match limit.

    The version holds the reader's version, so this is exactly the engine match_tool.py ai-eval
    --engine jev --summary reader uses, and the saved matches of that tool are used for free.
    """

    return JevEngine(
        session, OPENROUTER_API_KEY, JEV_MODEL, setup["question"], setup["profiles"],
        setup.get("fit_threshold", JEV_FIT_THRESHOLD), JEV_STRONG_THRESHOLD, JEV_MAX_MATCHES,
        summary_mode="reader", reader_version=setup["reader"]["version"],
        estimated_cost=setup.get("estimated_match_cost", ESTIMATED_COST_PER_JEV_MATCH),
        strong_only=setup.get("strong_only", frozenset()),
    )


def split_repeats(selected: list[dict],
                  link_column: str = COMPLAINT_LINK_COLUMN) -> tuple[list[dict], list[dict]]:
    """Split the rows into the first row of each link and the repeats of an earlier link.

    Only the first row of a link is queued: two rows with one link running at the same moment
    would both be paid. The links are compared stripped, so spaces around a cell do not matter.
    """

    first_rows = []
    repeats = []
    seen = set()
    for row in selected:
        link = str(row.get(link_column, "")).strip()
        if link in seen:
            repeats.append(row)
            continue
        seen.add(link)
        first_rows.append(row)
    return (first_rows, repeats)


def repeats_message(repeats: list[dict]) -> str | None:
    """One log line for the rows left out as repeats, with at most twenty row numbers."""

    if not repeats:
        return None
    shown = []
    for row in repeats[:MAX_REPEAT_ROWS_IN_LOG]:
        shown.append(str(row["row_index"]))
    return (f"run: {len(repeats)} repeats left out, only the first row of a link is queued: "
            f"{', '.join(shown)}")


def match_plan(pool: ConnectionPool, selected: list[dict], setup: dict, prompt_change: str = "stop",
               lookup_enabled: bool = True, repeats: int = 0,
               home_expert: str | None = None) -> tuple[dict | None, str | None]:
    """What a match run would do with the selected rows, read from the store only. Free.

    One query per kind over every selected link, so a tab of thousands plans in seconds. The
    answers are counted only for the complaints that have both a reading and a match: those are
    the ones whose experts are known. An answer without its fit label is counted as to buy, and a
    saved answer made with another prompt is used as it is unless prompt_change is "redo".
    """

    urls = []
    for row in selected:
        urls.append(str(row.get(COMPLAINT_LINK_COLUMN, "")).strip())

    readings, error = load_readings_of_urls(pool, urls, setup["reader"]["version"])
    if error:
        return (None, error)
    matches, error = load_matches_of_urls(pool, urls, setup["jev_version"])
    if error:
        return (None, error)
    extracts, error = load_extracts_of_urls(pool, urls)
    if error:
        return (None, error)

    engine = make_engine(setup, None)
    complaints = len(selected)
    readings_saved = len(readings)
    matches_saved = len(matches)

    no_pdf = 0
    for url in urls:
        if url in readings:
            continue
        if is_non_pdf_link(url, NON_PDF_HOSTS):
            no_pdf += 1

    to_read = complaints - readings_saved - no_pdf
    to_match = complaints - matches_saved - no_pdf

    named = {}
    for row in selected:
        named[row[COMPLAINT_LINK_COLUMN].strip()] = row.get(SCREENED_EXPERTS_KEY) or []

    answers_saved = 0
    answers_to_buy = 0
    lookups_owed = 0
    for url in urls:
        if url not in readings or url not in matches:
            continue
        predictions = engine.predictions(matches[url], named.get(url, []))
        saved = {}
        for entry in extracts.get(url, []):
            saved[entry["expert"]] = entry
        for expert in experts_to_ask(predictions, home=home_expert):
            prompts = setup["prompts_by_expert"][expert]
            if written_from_reading(expert, prompts):
                continue
            entry = saved.get(expert)
            if entry is None or fit_is_missing(entry.get("extract") or {}, prompts["fit_field"]):
                answers_to_buy += 1
                continue
            if entry.get("prompt_version") == prompts["expert_version"] or prompt_change != "redo":
                answers_saved += 1
                if lookup_still_owed(entry, lookup_enabled, prompts["lookup_rule"]):
                    lookups_owed += 1
            else:
                answers_to_buy += 1

    older_prompts = 0
    for entries in extracts.values():
        for entry in entries:
            prompts = setup["prompts_by_expert"].get(entry["expert"])
            if prompts is None or written_from_reading(entry["expert"], prompts):
                continue
            if entry.get("prompt_version") != prompts["expert_version"]:
                older_prompts += 1

    plan = {
        "complaints": complaints,
        "no pdf": no_pdf,
        "repeats": repeats,
        "readings saved": readings_saved,
        "matches saved": matches_saved,
        "to read": to_read,
        "to match": to_match,
        "answers saved": answers_saved,
        "answers to buy": answers_to_buy,
        "lookups owed": lookups_owed,
        "answers with an older prompt": older_prompts,
    }
    return (plan, None)


def match_estimate(plan: dict) -> float:
    """Rough cost of the plan: a whole complaint to read, a saved reading only to match, answers.

    The reading and match estimates come from config, so a complaint that still needs both costs
    ESTIMATED_COST_PER_MATCH_ROW, and a complaint that only needs the match costs the difference.
    """

    read_not_matched = max(0, plan["readings saved"] - plan["matches saved"])
    return (plan["to read"] * ESTIMATED_COST_PER_MATCH_ROW
            + read_not_matched * (ESTIMATED_COST_PER_MATCH_ROW - ESTIMATED_COST_PER_READING)
            + plan["answers to buy"] * ESTIMATED_LLM_COST_PER_ROW)


def match_paid_work(plan: dict) -> int:
    """How many complaints or answers of the plan may still make a paid call."""

    return (plan["to read"] + plan["to match"] + plan["answers to buy"]
            + plan["lookups owed"])


def match_plan_message(plan: dict, estimate: float) -> str:
    """The plan as one log line, in the same order as the keys of the plan."""

    parts = []
    for key in PLAN_KEYS:
        parts.append(f"{plan[key]} {key}")
    return f"match plan: {', '.join(parts)}. Estimated cost about ${estimate:.2f}"


def match_prompt_change_error(plan: dict, prompt_change: str) -> str | None:
    """The run stops when saved answers were made with another prompt and nobody said what to do."""

    changed = plan["answers with an older prompt"]
    if changed == 0 or prompt_change != "stop":
        return None
    return (f"prompt: up to {changed} saved answers were made with a different version of the "
            "prompt. Rerun with --redo-changed to pay for them again, or --keep-old to use the "
            "old answers")


def make_match_row_worker(pool: ConnectionPool, mistral_client, openrouter_client, setup: dict,
                          lookup_enabled: bool, redo_changed: bool,
                          make_session: Callable[[], object] = get_decisions_session,
                          home_expert: str | None = None
                          ) -> Callable[[], Callable[[dict, object], tuple[list[dict], float]]]:
    """The factory run_workers calls once per thread: its own Jev session and engine, then the row.

    A requests.Session is not thread safe, so the session and the engine behind it belong to the
    thread that asks the questions.
    """

    def new_row_worker(month=None) -> Callable[[dict, object], tuple[list[dict], float]]:
        engine = make_engine(setup, make_session())

        def row_worker(input_row: dict, steps) -> tuple[list[dict], float]:
            return process_match_row(
                pool, mistral_client, openrouter_client, engine, setup["reader"],
                setup["prompts_by_expert"], input_row, lookup_enabled, redo_changed, steps=steps,
                month=month, home_expert=home_expert,
            )

        return row_worker

    return new_row_worker


def run_match_pipeline(pool: ConnectionPool, service, mistral_client, openrouter_client, link: str,
                       input_tab: str | None, output_tab: str | None, start_row: int,
                       limit: int | None, lookup_enabled: bool, prompt_change: str, dry_run: bool,
                       max_cost: float | None, workers: int,
                       profiles_path: str = DEFAULT_PROFILES_PATH,
                       make_session: Callable[[], object] = get_decisions_session,
                       home_expert: str | None = None,
                       screened: str | None = None,
                       screened_decision: str = "PRIORITY",
                       screened_cases: str = "covered"
                       ) -> tuple[dict | None, str | None]:
    """Read a whole tab, plan it, queue the first row of each link, and run every complaint.

    A dry run reads the sheet and the store, logs the plan and stops before a run is created and
    before a client or a session is built. prompt_change is "stop", "redo" or "keep", as in an
    expert run. Rows with a link an earlier row already had are left out and counted in the run's
    settings. home_expert, the expert whose file this is, is always asked and is stored on the run.
    screened, a screening category, keeps the cases with screened_decision (PRIORITY or REVIEW) that one
    of our experts covers (screened_cases "covered"), that none covers ("uncovered"), or both ("all"),
    and matches them with the HubSpot experts; all three are stored on the run too.
    Returns (summary, None) or (None, error).
    """

    setup, error = load_setup_for(pool, screened, profiles_path)
    if error:
        return (None, error)
    error = home_expert_error(setup, home_expert)
    if error:
        return (None, error)

    if screened:
        limit_rows = None
    else:
        limit_rows = limit
    prepared, error = prepare_sheet(service, link, input_tab, output_tab, start_row, limit_rows)
    if error:
        return (None, error)
    sheet_id = prepared["sheet_id"]
    input_tab = prepared["input_tab"]
    selected = prepared["selected"]
    if screened:
        selected, error = keep_screened(pool, screened, selected, screened_decision, screened_cases)
        if error:
            return (None, error)
        if limit is not None:
            selected = selected[:limit]

    first_rows, repeats = split_repeats(selected)
    lookup_state = "on"
    if not lookup_enabled:
        lookup_state = "off"
    logging.info(f"{len(selected)} rows to process from {input_tab}, match run, email lookup {lookup_state}")
    message = repeats_message(repeats)
    if message:
        logging.info(message)

    if home_expert:
        logging.info(f"home expert {home_expert} is asked on every complaint")
    plan, error = match_plan(pool, first_rows, setup, prompt_change, lookup_enabled, len(repeats),
                             home_expert=home_expert)
    if error:
        return (None, error)
    estimate = match_estimate(plan)
    logging.info(match_plan_message(plan, estimate))

    paid = match_paid_work(plan)
    _, month_error = check_month(pool, expire_holds=not dry_run)
    if month_error:
        if not dry_run and paid > 0:
            return (None, month_error)
        if dry_run:
            logging.warning(f"a real run would stop here: {month_error}")
        else:
            logging.warning(f"{month_error}; every selected complaint is saved, so this run "
                            "makes no paid calls")

    stop_error = match_prompt_change_error(plan, prompt_change)
    if dry_run:
        if stop_error:
            logging.warning(f"a real run would stop here: {stop_error}")
        return ({"dry_run": True, **plan, "estimated_cost_usd": round(estimate, 4)}, None)
    if stop_error:
        return (None, stop_error)

    settings = {
        "lookup_enabled": lookup_enabled,
        "prompt_change": prompt_change,
        "workers": workers,
        "max_cost": max_cost,
        "repeats": len(repeats),
        "reader_version": setup["reader"]["version"],
        "match_version": setup["jev_version"],
        "home_expert": home_expert,
        "screened": screened,
        "screened_decision": screened_decision if screened else None,
        "screened_cases": screened_cases if screened else None,
    }
    run_id, error = create_run(pool, sheet_id, input_tab, output_tab, MATCH_RUN_EXPERT, settings)
    if error:
        return (None, error)
    added, error = add_jobs(pool, run_id, first_rows)
    if error:
        return (None, error)
    logging.info(f"run {run_id}: {added} jobs added")

    make_row_worker = make_match_row_worker(
        pool, mistral_client, openrouter_client, setup, lookup_enabled, prompt_change == "redo",
        make_session=make_session, home_expert=home_expert,
    )
    summary, error = runner.run_workers(
        pool, mistral_client, openrouter_client, None, MATCH_RUN_EXPERT, run_id, workers,
        lookup_enabled, prompt_change == "redo", max_cost, make_row_worker=make_row_worker,
    )
    if error:
        return (None, error)
    return ({**summary, "repeats": len(repeats)}, None)


def resume_match_run(pool: ConnectionPool, mistral_client, openrouter_client, run_id: int,
                     expert: str | None, workers: int, max_cost: float | None,
                     lock_connection: psycopg.Connection | None = None,
                     profiles_path: str = DEFAULT_PROFILES_PATH,
                     make_session: Callable[[], object] = get_decisions_session
                     ) -> tuple[dict | None, str | None]:
    """Continue a stopped match run with the settings stored on it. No sheet read.

    Every working job goes back in the queue right away, because this process holds the run lock.
    The email lookup and prompt change settings, the repeats and the versions come from the run.
    A reader or match version that changed since the run was made gets one warning, then the run
    continues: a reading or match of another version is never used, so the complaints that are left
    are read and matched again, and paid again.
    """

    details, error = resume_details(pool, run_id, expert)
    if error:
        return (None, error)

    run = details["run"]
    settings = run["settings"] or {}
    lookup_enabled = details["lookup_enabled"]
    prompt_change = details["prompt_change"]

    home_expert = settings.get("home_expert")

    setup, error = load_setup_for(pool, settings.get("screened"), profiles_path)
    if error:
        return (None, error)
    error = home_expert_error(setup, home_expert)
    if error:
        return (None, error)

    jobs, error = queued_jobs(pool, run_id)
    if error:
        return (None, error)
    plan, error = match_plan(pool, jobs, setup, prompt_change, lookup_enabled, home_expert=home_expert)
    if error:
        return (None, error)
    paid = match_paid_work(plan)
    _, month_error = check_month(pool)
    if month_error:
        if paid:
            return (None, month_error)
        logging.warning(f"{month_error}; every remaining complaint is saved, so this resume "
                        "makes no paid calls")

    owns_lock = lock_connection is None
    if owns_lock:
        lock_connection, error = acquire_run_lock(pool.conninfo, run_id)
        if error:
            return (None, error)
    try:
        error = cleared_run_error(pool, run_id)
        if error:
            return (None, error)
        requeued, error = requeue_working(pool, run_id)
        if error:
            return (None, error)

        if (settings.get("reader_version") != setup["reader"]["version"]
                or settings.get("match_version") != setup["jev_version"]):
            logging.warning(f"run {run_id}: the reader or match version changed since the run was "
                            "made; what is left will be read and matched again with today's version")

        lookup_state = "on"
        if not lookup_enabled:
            lookup_state = "off"
        logging.info(f"run {run_id}: {requeued} working jobs back in the queue, match run, "
                     f"email lookup {lookup_state}")

        make_row_worker = make_match_row_worker(
            pool, mistral_client, openrouter_client, setup, lookup_enabled,
            prompt_change == "redo", make_session=make_session, home_expert=home_expert,
        )
        return runner.run_workers(pool, mistral_client, openrouter_client, None, MATCH_RUN_EXPERT,
                                  run_id, workers, lookup_enabled, prompt_change == "redo", max_cost,
                                  lock_connection=lock_connection,
                                  make_row_worker=make_row_worker)
    finally:
        if owns_lock:
            release_run_lock(lock_connection)
