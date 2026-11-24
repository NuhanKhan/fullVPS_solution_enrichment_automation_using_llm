import logging
import time

from enrichment.ask_experts import experts_to_ask
from enrichment.config import COMPLAINT_LINK_COLUMN
from enrichment.email_lookup import known_from_saved
from enrichment.format_output import build_output_rows, format_value
from enrichment.pipeline import get_text, process_row
from enrichment.reader import read_case
from enrichment.steps import NO_STEPS, elapsed_ms, now_utc
from enrichment.store import (
    load_extracts_of_url,
    load_match,
    load_reading,
    save_match,
    save_reading,
)

# The reading fields a row with no expert keeps.
READING_ROW_FIELDS = ("plaintiff_firm", "case_name_short", "claim_amount", "summary")

# Rank labels for an apart expert and for a row that no expert fits.
RANK_APART = "apart"
RANK_NONE = "none"


class TextOnce:
    """Read one complaint's text at the first call and give the same answer afterwards.

    The text is paid for once, however many experts ask for it. A failed text is not tried
    again within the row: the failure is a property of the document, not of the expert.
    """

    def __init__(self, pool, mistral_client, row_index: int, url: str, steps=NO_STEPS):
        self.pool = pool
        self.mistral_client = mistral_client
        self.row_index = row_index
        self.url = url
        self.steps = steps
        self.asked = False
        self.result = None

    def __call__(self) -> dict:
        if self.asked:
            return {**self.result, "cost": 0.0}

        self.result = get_text(self.pool, self.mistral_client, self.row_index, self.url, steps=self.steps)
        self.asked = True
        return self.result


class ExpertSteps:
    """The step recorder of one expert's call, with the expert's key in front of every detail."""

    def __init__(self, steps, expert: str):
        self.steps = steps
        self.expert = expert

    def record(self, step: str, status: str, started_at, duration_ms: int, cost: float = 0.0,
               detail: str = "", meta: dict | None = None) -> None:
        if detail:
            marked = f"{self.expert}: {detail}"
        else:
            marked = self.expert
        self.steps.record(step, status, started_at, duration_ms, cost, marked, meta=meta)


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

    for index, output_row in enumerate(rows):
        if index < len(attorneys):
            output_row["attorney_side"] = format_value(attorneys[index].get("side"))
        else:
            output_row["attorney_side"] = ""
        add_match_columns([output_row], rank, "", percent, matched, reading.get("summary"))
    return rows


def read_complaint(pool, openrouter_client, reader: dict, row_index: int, url: str,
                   text_source, steps) -> dict:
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

    started = time.monotonic()
    started_at = now_utc()
    reading, read_cost, meta, error = read_case(openrouter_client, reader["template"],
                                               pdf_result["text"])
    duration = elapsed_ms(started)
    seconds = time.monotonic() - started
    if error:
        steps.record("read", "failed", started_at, duration, read_cost, error, meta=meta)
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
    steps.record("read", "ok", started_at, duration, read_cost, f"{attorneys} attorneys", meta=meta)
    return {"reading": reading, "source": pdf_result["source"], "text_cost": text_cost,
            "read_cost": read_cost, "pdf_result": pdf_result, "error": None}


def match_complaint(pool, engine, url: str, reader_summary: str, row_index: int, steps) -> dict:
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

    started = time.monotonic()
    started_at = now_utc()
    matches, cost, meta, error = engine.ask({"url": url, "reader_summary": reader_summary})
    duration = elapsed_ms(started)
    seconds = time.monotonic() - started
    raw = meta.get("raw") or {}
    if error:
        steps.record("match", "failed", started_at, duration, cost, error, meta=meta)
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

    predictions = engine.predictions(entry)
    steps.record("match", "ok", started_at, duration, cost, match_detail(predictions, raw.get("unknown") or []),
                 meta=meta)
    return {"entry": entry, "cost": cost, "error": None, "raw": raw}


def saved_lookups(pool, row_index: int, url: str) -> dict:
    """The email answers already saved for this complaint, across every expert."""

    rows, error = load_extracts_of_url(pool, url)
    if error:
        logging.warning(f"row {row_index}: saved lookups not read, every lookup may run: {error}")
        return {}
    return known_from_saved(rows)


def process_match_row(pool, mistral_client, openrouter_client, engine, reader, prompts_by_expert,
                      row: dict, lookup_enabled: bool, redo_changed: bool,
                      steps=NO_STEPS) -> tuple[list[dict], float]:
    """One complaint that nobody sorted: read it, match it, then run the experts that fit.

    The text is read once, the email of an attorney is looked up once, and nothing already paid
    for is paid again. A failed text or reading gives one error row, a failed match gives the
    reading's rows, and a failed expert leaves the other experts' rows in place. Never raises. An
    answer made with an older prompt is used as it is unless redo_changed is set.
    Returns (output rows, dollars spent on this complaint).
    """

    row_index = row["row_index"]
    url = row[COMPLAINT_LINK_COLUMN].strip()
    text_source = TextOnce(pool, mistral_client, row_index, url, steps)
    cost = 0.0

    read = read_complaint(pool, openrouter_client, reader, row_index, url, text_source, steps)
    cost += read["text_cost"] + read["read_cost"]
    if read["error"]:
        logging.error(f"row {row_index}: {read['error']}")
        extract_error = None
        if read["pdf_result"] is not None and not read["pdf_result"]["error"]:
            extract_error = read["error"]
        return failure_rows("", row, read["pdf_result"], extract_error), cost

    reading = read["reading"]
    source = read["source"]
    match = match_complaint(pool, engine, url, reading.get("summary") or "", row_index, steps)
    cost += match["cost"]

    if match["error"]:
        logging.error(f"row {row_index}: match: {match['error']}")
        return reading_rows(row, reading, source, extract_error=f"match: {match['error']}", rank=""), cost

    predictions = engine.predictions(match["entry"])
    if not predictions:
        top = top_score(match["raw"])
        percent = top[1] if top else ""
        matched = f"{top[0]} {top[1]}" if top else ""
        logging.info(f"row {row_index}: no expert fits, the reading's attorneys are kept")
        return reading_rows(row, reading, source, percent=percent, matched=matched), cost

    ranks = rank_map(predictions)
    matched = matched_experts_text(predictions)
    chosen = {}
    for entry in predictions:
        chosen[entry["expert"]] = entry
    known = saved_lookups(pool, row_index, url)

    output_rows = []
    for expert in experts_to_ask(predictions):
        entry = chosen[expert]
        prompts = prompts_by_expert.get(expert)
        if prompts is None:
            error = f"prompt: no prompts loaded for expert {expert}"
            logging.error(f"row {row_index}: {error}")
            expert_rows = failure_rows(expert, row, source_pdf_result(source), error)
        else:
            expert_rows, expert_cost = process_row(
                pool, mistral_client, openrouter_client, prompts, expert, row, lookup_enabled,
                redo_changed, steps=ExpertSteps(steps, expert), text_source=text_source,
                known_emails=known,
            )
            cost += expert_cost
        add_match_columns(expert_rows, ranks[expert], entry["fit"], entry["confidence"], matched,
                          reading.get("summary"))
        output_rows.extend(expert_rows)

    logging.info(f"row {row_index}: {len(predictions)} experts fit, {len(output_rows)} rows, "
                 f"cost ${cost:.4f}")
    return output_rows, cost
