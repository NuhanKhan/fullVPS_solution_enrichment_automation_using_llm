import logging

from psycopg_pool import ConnectionPool

from enrichment.answer_key import load_answer_key
from enrichment.config import (
    JEV_FIT_THRESHOLD,
    JEV_MAX_MATCHES,
    JEV_MODEL,
    JEV_STRONG_THRESHOLD,
    MATCH_APART,
)
from enrichment.jev_match import jev_version, load_jev_question, predictions_from_scores
from enrichment.match_eval import evaluate, format_report
from enrichment.match_sample import sample_cases
from enrichment.reader import load_reader_prompt, reader_version
from enrichment.store import load_attorney_rows, load_match, load_reading

EMAIL_BUCKETS = ("same", "fewer", "more", "one_none", "different")
COUNT_BUCKETS = ("same", "fewer", "more")
FOUND_FITS = ("strong_fit", "possible_fit")


def band_of(predictions: list[dict], expert: str) -> str:
    """The band the answer puts one expert in: strong_fit, possible_fit, or none."""

    for entry in predictions:
        if entry.get("expert") == expert:
            fit = entry.get("fit")
            if fit in FOUND_FITS:
                return fit
            return "none"
    return "none"


def band_agreement(cases: list[dict], first: dict[str, list[dict]],
                   second: dict[str, list[dict]]) -> dict:
    """How often the two answers put a judged pair in the same band. Nothing is called."""

    same = 0
    total = 0
    for case in cases:
        url = case["url"]
        for expert in (case.get("judged") or {}):
            total += 1
            if band_of(first.get(url, []), expert) == band_of(second.get(url, []), expert):
                same += 1
    return {"same": same, "total": total}


def attorney_list(value: object) -> list:
    """An attorney list from a stored reply, empty when the value is not a list."""

    if isinstance(value, list):
        return value
    return []


def emails_of(attorneys: list) -> set[str]:
    """The email addresses of one attorney list, lowercased, blanks left out."""

    emails = set()
    for attorney in attorneys:
        if not isinstance(attorney, dict):
            continue
        email = attorney.get("email")
        if isinstance(email, str) and email.strip():
            emails.add(email.strip().lower())
    return emails


def email_relation(reading_emails: set, saved_emails: set) -> str:
    """same, fewer, more, one_none, or different when the sets differ but are the same size."""

    if not reading_emails and not saved_emails:
        return "same"
    if not reading_emails or not saved_emails:
        return "one_none"
    if reading_emails == saved_emails:
        return "same"
    if reading_emails < saved_emails:
        return "fewer"
    if reading_emails > saved_emails:
        return "more"
    if len(reading_emails) < len(saved_emails):
        return "fewer"
    if len(reading_emails) > len(saved_emails):
        return "more"
    return "different"


def count_relation(reading_count: int, saved_count: int) -> str:
    if reading_count == saved_count:
        return "same"
    if reading_count < saved_count:
        return "fewer"
    return "more"


def attorney_agreement(pairs: list[tuple]) -> dict:
    """Compare the reading's attorney list with the saved answer's, pair by pair.

    pairs holds (reading attorneys, saved attorneys) for each case answered twice. The counts are
    the whole answer; no email address, name or firm goes into the result.
    """

    emails = {name: 0 for name in EMAIL_BUCKETS}
    counts = {name: 0 for name in COUNT_BUCKETS}

    for reading_attorneys, saved_attorneys in pairs:
        reading = attorney_list(reading_attorneys)
        saved = attorney_list(saved_attorneys)
        emails[email_relation(emails_of(reading), emails_of(saved))] += 1
        counts[count_relation(len(reading), len(saved))] += 1

    return {"cases": len(pairs), "emails": emails, "attorneys": counts}


def best_saved_attorneys(rows: list[tuple]) -> dict:
    """The saved answer with the most attorneys for each url, first expert on a tie.

    Every expert reads the same document, so the longest saved list is the most complete one and
    is the fairest thing to hold the reading against.
    """

    best = {}
    for url, expert, extract in rows:
        attorneys = []
        if isinstance(extract, dict):
            attorneys = attorney_list(extract.get("attorneys"))
        current = best.get(url)
        if current is None or len(attorneys) > len(current[0]) or (
                len(attorneys) == len(current[0]) and expert < current[1]):
            best[url] = (attorneys, expert)
    return {url: attorneys for url, (attorneys, _expert) in best.items()}


def attorney_pairs(shared: list[dict], readings: dict, saved: dict) -> list[tuple]:
    """The reading's attorney list and the saved answer's, for every case answered twice."""

    pairs = []
    for case in shared:
        url = case["url"]
        reading = readings.get(url) or {}
        pairs.append((attorney_list(reading.get("attorneys")), saved.get(url) or []))
    return pairs


def band_text(agreement: dict) -> str:
    """The same band count next to its rate, so a small sample stays visible."""

    total = agreement["total"]
    if not total:
        return "band agreement: 0/0 judged pairs in the same band (no rate)"
    return (f"band agreement: {agreement['same']}/{total} judged pairs in the same band "
            f"({agreement['same'] / total * 100:.1f}%)")


def format_summaries_report(result: dict) -> str:
    """The two reports under each other, then the band agreement and the attorney counts."""

    emails = result["attorneys"]["emails"]
    counts = result["attorneys"]["attorneys"]
    lines = [
        "Expert summaries:",
        format_report(result["expert"]),
        "Reader summaries:",
        format_report(result["reader"]),
        band_text(result["band_agreement"]),
        "attorney emails: " + ", ".join(f"{name} {emails[name]}" for name in EMAIL_BUCKETS),
        "attorney counts: " + ", ".join(f"{name} {counts[name]}" for name in COUNT_BUCKETS),
    ]
    return "\n".join(lines)


def compare_summaries(pool: ConnectionPool, sample: list[dict], expert_version: str,
                      reader_version_value: str, reading_version_value: str,
                      fit_threshold: float, strong_threshold: float,
                      max_matches: int) -> tuple[dict | None, str | None]:
    """Score Jev's answers on both summaries for the cases it answered twice. Nothing is called.

    reader_version_value is the version of the Jev answer made from the reading (it holds the
    reader's fingerprint), reading_version_value is the version the reading itself is stored under.
    """

    shared = []
    expert_predictions = {}
    reader_predictions = {}
    expert_unknown = {}
    reader_unknown = {}

    for case in sample:
        url = case["url"]
        expert_entry, error = load_match(pool, url, expert_version)
        if error:
            return None, error
        reader_entry, error = load_match(pool, url, reader_version_value)
        if error:
            return None, error
        if expert_entry is None or reader_entry is None:
            continue

        shared.append(case)
        expert_raw = expert_entry.get("raw") or {}
        reader_raw = reader_entry.get("raw") or {}
        expert_predictions[url] = predictions_from_scores(
            expert_raw.get("scores") or {}, fit_threshold, strong_threshold, max_matches, MATCH_APART,
        )
        reader_predictions[url] = predictions_from_scores(
            reader_raw.get("scores") or {}, fit_threshold, strong_threshold, max_matches, MATCH_APART,
        )
        expert_unknown[url] = list(expert_raw.get("unknown") or [])
        reader_unknown[url] = list(reader_raw.get("unknown") or [])

    readings = {}
    for case in shared:
        entry, error = load_reading(pool, case["url"], reading_version_value)
        if error:
            return None, error
        readings[case["url"]] = (entry or {}).get("reading") or {}

    rows, error = load_attorney_rows(pool)
    if error:
        return None, error
    saved = best_saved_attorneys(rows)

    result = {
        "cases": len(shared),
        "expert": evaluate(shared, expert_predictions, expert_unknown, MATCH_APART),
        "reader": evaluate(shared, reader_predictions, reader_unknown, MATCH_APART),
        "band_agreement": band_agreement(shared, expert_predictions, reader_predictions),
        "attorneys": attorney_agreement(attorney_pairs(shared, readings, saved)),
    }
    result["report"] = format_summaries_report(result)
    return result, None


def run_compare_summaries(pool: ConnectionPool, profiles: dict, args) -> int:
    """Print both reports for the cases answered twice. Free: no API and no client."""

    template, error = load_reader_prompt()
    if error:
        logging.error(error)
        return 1
    reader_fingerprint = reader_version(template)

    question, error = load_jev_question()
    if error:
        logging.error(error)
        return 1

    cases, error = load_answer_key(pool)
    if error:
        logging.error(error)
        return 1

    sample, _short = sample_cases(cases, args.per_expert, args.seed)
    expert_value = jev_version(profiles, question, JEV_MODEL)
    reader_value = jev_version(profiles, question, JEV_MODEL, reader_fingerprint)

    result, error = compare_summaries(
        pool, sample, expert_value, reader_value, reader_fingerprint,
        JEV_FIT_THRESHOLD, JEV_STRONG_THRESHOLD, JEV_MAX_MATCHES,
    )
    if error:
        logging.error(error)
        return 1

    logging.info(result["report"])
    logging.info(f"cases both summaries answered: {result['cases']}")
    return 0
