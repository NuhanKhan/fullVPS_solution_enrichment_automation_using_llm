import logging
import time

from enrichment.ask_experts import experts_to_ask
from enrichment.budget import MonthBudget
from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    ESTIMATED_COST_PER_READING,
    MATCH_FROM_READING,
    SCREENED_EXPERTS_KEY,
    SCREENED_SPECIALTY_KEY,
)
from enrichment.email_lookup import fill_missing_emails, known_from_saved, name_key
from enrichment.format_output import build_output_rows, format_value
from enrichment.pipeline import get_text, process_row
from enrichment.reader import read_case
from enrichment.reading_extract import extract_from_reading
from enrichment.spec_fields import (
    no_suitable_expert,
    spec_values,
    uncovered_and_answered,
)
from enrichment.steps import NO_STEPS, elapsed_ms, now_utc
from enrichment.store import (
    load_extracts_of_url,
    load_match,
    load_reading,
    load_reading_lookups,
    save_match,
    save_reading,
    save_reading_lookups,
)

# The reading fields a row with no expert keeps.
READING_ROW_FIELDS = ("plaintiff_firm", "case_name_short", "claim_amount", "summary")

# Rank labels for an apart expert and for a row that no expert fits.
RANK_APART = "apart"
RANK_NONE = "none"
# The key of the rows that belong to no expert, and of the lookup prompts they use
NO_EXPERT = ""
# The expert whose file the complaint came from, asked although the matchmaker did not choose it.
RANK_HOME = "home"


class TextOnce:
    """Read one complaint's text at the first call and give the same answer afterwards.

    The text is paid for once, however many experts ask for it. A failed text is not tried
    again within the row: the failure is a property of the document, not of the expert.
    """

    def __init__(self, pool, mistral_client, row_index: int, url: str, steps=NO_STEPS,
                 month: MonthBudget | None = None):
        self.pool = pool
        self.mistral_client = mistral_client
        self.row_index = row_index
        self.url = url
        self.steps = steps
        self.month = month
        self.asked = False
        self.result = None

    def __call__(self) -> dict:
        if self.asked:
            return {**self.result, "cost": 0.0}

        self.result = get_text(self.pool, self.mistral_client, self.row_index, self.url,
                               steps=self.steps, month=self.month)
        if self.result.get("reservation") and self.month is not None:
            self.month.settle(self.result["reservation"], recorded=True)
            self.result["reservation"] = None
        self.asked = True
        return self.result


class ExpertSteps:
    """The step recorder of one expert's call, with the expert's key in front of every detail."""

    def __init__(self, steps, expert: str):
        self.steps = steps
        self.expert = expert

    last_failed = False

    @property
    def budget_stopped(self) -> bool:
        return getattr(self.steps, "budget_stopped", False)

    @budget_stopped.setter
    def budget_stopped(self, value: bool) -> None:
        self.steps.budget_stopped = value

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float = 0.0,
               detail: str = "", meta: dict | None = None,
               reservation: int | None = None) -> None:
        if detail:
            marked = f"{self.expert}: {detail}"
        else:
            marked = self.expert
        self.steps.record(step, status, started_at, duration_ms, cost, marked, meta=meta,
                          reservation=reservation)
        self.last_failed = getattr(self.steps, "last_failed", False)


def match_detail(predictions: list[dict], unknown: list[str]) -> str:
    """The match step's detail: how many experts fit, with key and percentage only.

    An expert the engine gave no usable answer for is counted, because it can never be a match.
    """

    parts = []
    for entry in predictions:
        parts.append(f"{entry['expert']} {entry['confidence']}")

    detail = f"{len(parts)} experts"
    if parts:
        detail += f": {', '.join(parts)}"
    if unknown:
        detail += f"; {len(unknown)} not answered"
    return detail


def matched_experts_text(predictions: list[dict]) -> str:
    """Every predicted expert with its percentage, as one cell value."""

    parts = []
    for entry in predictions:
        parts.append(f"{entry['expert']} {entry['confidence']}")
    return "; ".join(parts)


def rank_map(predictions: list[dict]) -> dict:
    """The rank of every predicted expert: 1, 2, 3, or apart for an expert outside the ranking."""

    ranks = {}
    rank = 0
    for entry in predictions:
        if entry.get("apart") is True:
            ranks[entry["expert"]] = RANK_APART
            continue
        rank += 1
        ranks[entry["expert"]] = rank
    return ranks


def top_score(raw: dict | None) -> tuple[str, int] | None:
    """The expert with the highest fit percentage in the raw scores, even below the fit threshold."""

    scores = (raw or {}).get("scores") or {}
    best = None
    for expert in sorted(scores):
        values = scores[expert]
        if not isinstance(values, list) or len(values) < 3:
            continue
        percent = round(100 * (values[1] + values[2]))
        if best is None or percent > best[1]:
            best = (expert, percent)
    return best


def add_match_columns(rows: list[dict], rank, fit: str, percent, matched: str,
                      summary: str | None) -> list[dict]:
    """Add the match columns to every row, after the default ones."""

    for row in rows:
        row["match_rank"] = format_value(rank)
        row["match_fit"] = format_value(fit)
        row["match_percent"] = format_value(percent)
        row["matched_experts"] = format_value(matched)
        row["reader_summary"] = format_value(summary)
    return rows


def source_pdf_result(source: str | None) -> dict:
    """The text result a row carries when the text was not needed for that row."""

    return {"text": "", "source": source or "", "error": None, "cost": 0.0}


def failure_rows(expert: str, row: dict, pdf_result: dict, extract_error: str | None) -> list[dict]:
    """The one row of a failed text, reading or expert, still carrying the match columns."""

    rows = build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, pdf_result, None, extract_error)
    return add_match_columns(rows, "", "", "", "", "")


def add_attorney_side(rows: list[dict], attorneys: list[dict]) -> list[dict]:
    """Write each row's attorney_side from the reading's attorney list, by position."""

    for index, output_row in enumerate(rows):
        if index < len(attorneys):
            output_row["attorney_side"] = format_value(attorneys[index].get("side"))
        else:
            output_row["attorney_side"] = ""
    return rows


def reading_rows(row: dict, reading: dict, source: str | None, extract_error: str | None = None,
                 rank: str = RANK_NONE, percent="", matched: str = "") -> list[dict]:
    """One row per attorney of the reading, with the reading's case fields and no expert."""

    extract = {}
    for field in READING_ROW_FIELDS:
        extract[field] = reading.get(field)
    attorneys = reading.get("attorneys") or []
    extract["attorneys"] = attorneys
    rows = build_output_rows("", row, COMPLAINT_LINK_COLUMN, source_pdf_result(source), extract,
                             extract_error)

    add_attorney_side(rows, attorneys)
    for output_row in rows:
        add_match_columns([output_row], rank, "", percent, matched, reading.get("summary"))
    return rows


def read_complaint(pool, openrouter_client, reader: dict, row_index: int, url: str,
                   text_source, steps, month: MonthBudget | None = None) -> dict:
    """A stored reading, or the text then the reader. Never raises for a failed call.

    Returns a reading dict with the reading, its source, what the text and the reading cost, the
    text result, and the error. A failed reading is not stored. A failed text records no read step:
    the step that failed (download, native_text or ocr) is already recorded.
    """

    started = time.monotonic()
    started_at = now_utc()
    stored, error = load_reading(pool, url, reader["version"])
    if error:
        logging.warning(f"row {row_index}: could not read the stored reading, reading again: {error}")
    if stored is not None:
        steps.record("read", "skipped", started_at, elapsed_ms(started), 0.0, "saved reading used")
        return {"reading": stored["reading"], "source": stored.get("source"), "text_cost": 0.0,
                "read_cost": 0.0, "pdf_result": None, "error": None}

    pdf_result = text_source()
    text_cost = pdf_result["cost"]
    if pdf_result["error"]:
        return {"reading": None, "source": pdf_result["source"], "text_cost": text_cost,
                "read_cost": 0.0, "pdf_result": pdf_result, "error": pdf_result["error"]}

    reservation = None
    if month is not None:
        reservation, budget_error = month.reserve(ESTIMATED_COST_PER_READING, "read")
        if budget_error:
            if budget_error.startswith("budget:"):
                steps.budget_stopped = True
            return {"reading": None, "source": pdf_result["source"], "text_cost": text_cost,
                    "read_cost": 0.0, "pdf_result": pdf_result, "error": budget_error}

    started = time.monotonic()
    started_at = now_utc()
    reading, read_cost, meta, error = read_case(openrouter_client, reader["template"],
                                               pdf_result["text"])
    duration = elapsed_ms(started)
    seconds = time.monotonic() - started
    if error:
        steps.record("read", "failed", started_at, duration, read_cost, error, meta=meta,
                     reservation=reservation)
        if reservation and steps.last_failed and month is not None:
            month.settle(reservation, recorded=False)
        return {"reading": None, "source": pdf_result["source"], "text_cost": text_cost,
                "read_cost": read_cost, "pdf_result": pdf_result, "error": error}

    entry = {
        "url": url,
        "version": reader["version"],
        "reading": reading,
        "cost": read_cost,
        "provider": meta.get("provider", ""),
        "tokens_in": meta.get("tokens_in", 0),
        "tokens_out": meta.get("tokens_out", 0),
        "tokens_reasoning": meta.get("tokens_reasoning", 0),
        "seconds": seconds,
        "source": pdf_result["source"],
    }
    _, save_error = save_reading(pool, entry)
    if save_error:
        logging.warning(f"row {row_index}: reading not kept: {save_error}")

    attorneys = len(reading.get("attorneys") or [])
    steps.record("read", "ok", started_at, duration, read_cost, f"{attorneys} attorneys", meta=meta,
                 reservation=reservation)
    if reservation and steps.last_failed and month is not None:
        month.settle(reservation, recorded=False)
    return {"reading": reading, "source": pdf_result["source"], "text_cost": text_cost,
            "read_cost": read_cost, "pdf_result": pdf_result, "error": None}


def match_complaint(pool, engine, url: str, reader_summary: str, row_index: int, steps,
                    month: MonthBudget | None = None, named: list[str] | tuple = ()) -> dict:
    """A stored match, or the engine's answer then the store. Never raises for a failed call.

    Returns the entry, its cost, the error, and the raw scores the engine kept.
    """

    started = time.monotonic()
    started_at = now_utc()
    stored, error = load_match(pool, url, engine.version)
    if error:
        logging.warning(f"row {row_index}: could not read the stored match, asking again: {error}")
    if stored is not None:
        steps.record("match", "skipped", started_at, elapsed_ms(started), 0.0, "saved match used")
        return {"entry": stored, "cost": 0.0, "error": None, "raw": stored.get("raw") or {}}

    reservation = None
    if month is not None:
        reservation, budget_error = month.reserve(engine.estimated_cost, "match")
        if budget_error:
            if budget_error.startswith("budget:"):
                steps.budget_stopped = True
            return {"entry": None, "cost": 0.0, "error": budget_error, "raw": {}}

    started = time.monotonic()
    started_at = now_utc()
    matches, cost, meta, error = engine.ask({"url": url, "reader_summary": reader_summary})
    duration = elapsed_ms(started)
    seconds = time.monotonic() - started
    raw = meta.get("raw") or {}
    if error:
        steps.record("match", "failed", started_at, duration, cost, error, meta=meta,
                     reservation=reservation)
        if reservation and steps.last_failed and month is not None:
            month.settle(reservation, recorded=False)
        return {"entry": None, "cost": cost, "error": error, "raw": raw}

    entry = {
        "url": url,
        "version": engine.version,
        "matches": matches,
        "dropped": meta.get("dropped") or {},
        "cost": cost,
        "provider": meta.get("provider", ""),
        "tokens_in": meta.get("tokens_in", 0),
        "tokens_out": meta.get("tokens_out", 0),
        "tokens_reasoning": meta.get("tokens_reasoning", 0),
        "seconds": seconds,
        "raw": raw,
    }
    _, save_error = save_match(pool, entry)
    if save_error:
        logging.warning(f"row {row_index}: match not kept: {save_error}")

    predictions = engine.predictions(entry, named)
    steps.record("match", "ok", started_at, duration, cost, match_detail(predictions, raw.get("unknown") or []),
                 meta=meta, reservation=reservation)
    if reservation and steps.last_failed and month is not None:
        month.settle(reservation, recorded=False)
    return {"entry": entry, "cost": cost, "error": None, "raw": raw}


def saved_lookups(pool, row_index: int, url: str) -> dict:
    """The email answers already saved for this complaint, across every expert and the reading rows.

    An answer with an email wins over one without, whatever table it comes from.
    """

    rows, error = load_extracts_of_url(pool, url)
    if error:
        logging.warning(f"row {row_index}: saved lookups not read, every lookup may run: {error}")
        rows = []
    known = known_from_saved(rows)

    reading_known, error = load_reading_lookups(pool, url)
    if error:
        logging.warning(f"row {row_index}: saved reading lookups not read, every lookup may run: {error}")
        return known
    for key, saved in reading_known.items():
        if key not in known or (saved["email"] and not known[key]["email"]):
            known[key] = saved
    return known


def from_reading_rows(pool, openrouter_client, expert: str, prompts: dict | None, row: dict,
                      reading: dict, source: str | None, lookup_enabled: bool, known: dict,
                      steps, month: MonthBudget | None = None) -> tuple[list[dict], float]:
    """The rows of an expert in MATCH_FROM_READING: the reading's data, its own email lookups.

    Nothing is read from or written to extracts. A lookup is remembered in reading_lookups, so an
    attorney is asked once per complaint over every expert and run. A failed lookup is not saved;
    an attorney without a usable name key is marked but never asked. Missing prompts give the rows
    without a lookup. Returns (output rows, lookup dollars).
    """

    row_index = row["row_index"]
    extract = extract_from_reading(reading)
    expert_steps = ExpertSteps(steps, expert)
    started = time.monotonic()
    started_at = now_utc()
    expert_steps.record("extract", "skipped", started_at, elapsed_ms(started), 0.0,
                        "written from the reading")

    cost = 0.0
    if prompts is not None:
        extract, cost, errors = fill_missing_emails(
            openrouter_client, prompts["lookup_system"], prompts["lookup_user"], extract,
            lookup_enabled, prompts["lookup_rule"], known=known, steps=expert_steps,
            remembered_only=True, month=month,
        )
        for lookup_error in errors:
            logging.error(f"row {row_index}: {lookup_error}")

        remembered = []
        for attorney in extract["attorneys"]:
            key = name_key(attorney)
            if attorney.get("search_query") and key is not None and key in known:
                remembered.append(attorney)
        _, error = save_reading_lookups(pool, row[COMPLAINT_LINK_COLUMN].strip(), remembered)
        if error:
            logging.warning(f"row {row_index}: reading lookup not kept: {error}")

    rows = build_output_rows(expert, row, COMPLAINT_LINK_COLUMN, source_pdf_result(source), extract,
                             None)
    return add_attorney_side(rows, reading.get("attorneys") or []), cost


def written_from_reading(expert: str, prompts: dict | None) -> bool:
    """An expert whose rows come from the neutral reading: MEDILEX, and a HubSpot expert without a prompt."""

    return expert in MATCH_FROM_READING or bool((prompts or {}).get("from_reading"))


def ask_expert(pool, mistral_client, openrouter_client, prompts_by_expert: dict, expert: str,
               row: dict, reading: dict | None, source: str | None, lookup_enabled: bool,
               redo_changed: bool, known: dict, text_source, steps,
               month: MonthBudget | None = None) -> tuple[list[dict], float]:
    """The rows of one chosen expert and what they cost, without the match columns.

    The reading expert writes its rows from the reading when there is one; without a reading its
    own prompt runs. An expert without loaded prompts gives its own error row. Never raises.
    """

    prompts = prompts_by_expert.get(expert)
    if written_from_reading(expert, prompts) and reading is not None:
        return from_reading_rows(
            pool, openrouter_client, expert, prompts, row, reading, source, lookup_enabled,
            known, steps, month=month,
        )
    if prompts is None:
        error = f"prompt: no prompts loaded for expert {expert}"
        logging.error(f"row {row['row_index']}: {error}")
        return failure_rows(expert, row, source_pdf_result(source), error), 0.0
    return process_row(
        pool, mistral_client, openrouter_client, prompts, expert, row, lookup_enabled,
        redo_changed, steps=ExpertSteps(steps, expert), text_source=text_source,
        known_emails=known, month=month,
    )


def contact_rows(pool, openrouter_client, prompts: dict, row: dict, reading: dict, source: str | None,
                 lookup_enabled: bool, known: dict, steps, month: MonthBudget | None,
                 percent, matched: str) -> tuple[list[dict], float]:
    """The reading's attorneys, with missing emails looked up, for a case none of our experts suits."""

    rows, cost = from_reading_rows(pool, openrouter_client, NO_EXPERT, prompts, row, reading, source,
                                   lookup_enabled, known, steps, month=month)
    return add_match_columns(rows, RANK_NONE, "", percent, matched, reading.get("summary")), cost


def fill_spec_columns(output_rows: list[dict], row: dict, reading: dict) -> None:
    values = spec_values(row[SCREENED_SPECIALTY_KEY], reading.get("case_name_short"), row.get("Case Name"))
    for output_row in output_rows:
        output_row.update(values)


def process_match_row(pool, mistral_client, openrouter_client, engine, reader, prompts_by_expert,
                      row: dict, lookup_enabled: bool, redo_changed: bool,
                      steps=NO_STEPS, month: MonthBudget | None = None,
                      home_expert: str | None = None) -> tuple[list[dict], float]:
    """One complaint that nobody sorted: read it, match it, then run the experts that fit.

    The text is read once, the email of an attorney is looked up once, and nothing already paid
    for is paid again. A failed text or reading gives one error row, a failed match gives the
    reading's rows, and a failed expert leaves the other experts' rows in place. Never raises. An
    answer made with an older prompt is used as it is unless redo_changed is set.

    home_expert is the expert whose file the complaint came from. Whenever the text could be read,
    it is asked too, with its own rank if the matchmaker ranked it, else the rank home; when nobody
    fits, its rows take the place of the reading's.

    A row with a screened specialty is a case that needs an expert. When none of ours suits it, or no
    job title of ours covers that specialty, its rows say which expert to look for, and hold the contacts for the client's general campaign.
    Returns (output rows, dollars spent on this complaint).
    """

    row_index = row["row_index"]
    url = row[COMPLAINT_LINK_COLUMN].strip()
    text_source = TextOnce(pool, mistral_client, row_index, url, steps, month=month)
    cost = 0.0

    read = read_complaint(pool, openrouter_client, reader, row_index, url, text_source, steps,
                          month=month)
    cost += read["text_cost"] + read["read_cost"]
    if read["error"]:
        logging.error(f"row {row_index}: {read['error']}")
        extract_error = None
        text_read = read["pdf_result"] is not None and not read["pdf_result"]["error"]
        if text_read:
            extract_error = read["error"]
        output_rows = failure_rows("", row, read["pdf_result"], extract_error)
        if home_expert and text_read:
            home_rows, home_cost = ask_expert(
                pool, mistral_client, openrouter_client, prompts_by_expert, home_expert, row, None,
                read["pdf_result"]["source"], lookup_enabled, redo_changed,
                saved_lookups(pool, row_index, url), text_source, steps, month=month,
            )
            cost += home_cost
            output_rows.extend(add_match_columns(home_rows, RANK_HOME, "", "", "", None))
        return output_rows, cost

    reading = read["reading"]
    source = read["source"]
    named = row.get(SCREENED_EXPERTS_KEY) or []
    match = match_complaint(pool, engine, url, reading.get("summary") or "", row_index, steps,
                            month=month, named=named)
    cost += match["cost"]

    if match["error"]:
        logging.error(f"row {row_index}: match: {match['error']}")
        output_rows = reading_rows(row, reading, source, extract_error=f"match: {match['error']}", rank="")
        if home_expert:
            home_rows, home_cost = ask_expert(
                pool, mistral_client, openrouter_client, prompts_by_expert, home_expert, row,
                reading, source, lookup_enabled, redo_changed, saved_lookups(pool, row_index, url),
                text_source, steps, month=month,
            )
            cost += home_cost
            output_rows.extend(add_match_columns(home_rows, RANK_HOME, "", "", "",
                                                 reading.get("summary")))
        return output_rows, cost

    predictions = engine.predictions(match["entry"], named)
    if not predictions:
        top = top_score(match["raw"])
        percent = top[1] if top else ""
        matched = f"{top[0]} {top[1]}" if top else ""
        if home_expert:
            logging.info(f"row {row_index}: no expert fits, the home expert {home_expert} is asked")
            home_rows, home_cost = ask_expert(
                pool, mistral_client, openrouter_client, prompts_by_expert, home_expert, row,
                reading, source, lookup_enabled, redo_changed, saved_lookups(pool, row_index, url),
                text_source, steps, month=month,
            )
            cost += home_cost
            return add_match_columns(home_rows, RANK_HOME, "", "", matched, reading.get("summary")), cost
        logging.info(f"row {row_index}: no expert fits, the reading's attorneys are kept")
        if row.get(SCREENED_SPECIALTY_KEY):
            output_rows, contact_cost = contact_rows(
                pool, openrouter_client, prompts_by_expert.get(NO_EXPERT), row, reading, source, lookup_enabled,
                saved_lookups(pool, row_index, url), steps, month, percent, matched,
            )
            fill_spec_columns(output_rows, row, reading)
            return output_rows, cost + contact_cost
        return reading_rows(row, reading, source, percent=percent, matched=matched), cost

    ranks = rank_map(predictions)
    matched = matched_experts_text(predictions)
    chosen = {}
    for entry in predictions:
        chosen[entry["expert"]] = entry
    known = saved_lookups(pool, row_index, url)

    output_rows = []
    for expert in experts_to_ask(predictions, home=home_expert):
        expert_rows, expert_cost = ask_expert(
            pool, mistral_client, openrouter_client, prompts_by_expert, expert, row, reading,
            source, lookup_enabled, redo_changed, known, text_source, steps, month=month,
        )
        cost += expert_cost
        entry = chosen.get(expert)
        if entry is None:
            add_match_columns(expert_rows, RANK_HOME, "", "", matched, reading.get("summary"))
        else:
            add_match_columns(expert_rows, ranks[expert], entry["fit"], entry["confidence"], matched,
                              reading.get("summary"))
        output_rows.extend(expert_rows)

    unsuited = no_suitable_expert(output_rows, prompts_by_expert)
    if row.get(SCREENED_SPECIALTY_KEY) and (unsuited or uncovered_and_answered(row, output_rows)):
        only_noes = not any(written_from_reading(output_row["expert"], prompts_by_expert.get(output_row["expert"]))
                            for output_row in output_rows)
        if unsuited and only_noes:
            contacts, contact_cost = contact_rows(
                pool, openrouter_client, prompts_by_expert.get(NO_EXPERT), row, reading, source, lookup_enabled,
                known, steps, month, "", matched,
            )
            cost += contact_cost
            output_rows.extend(contacts)
        fill_spec_columns(output_rows, row, reading)

    logging.info(f"row {row_index}: {len(predictions)} experts fit, {len(output_rows)} rows, "
                 f"cost ${cost:.4f}")
    return output_rows, cost
