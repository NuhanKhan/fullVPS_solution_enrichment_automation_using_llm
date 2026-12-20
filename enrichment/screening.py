"""One sheet row -> the screening request, and the model's reply -> a checked result. No network."""

import json
import math
import re

from enrichment.prompt_template import prompt_version

CASE_FIELDS = ("Case Name", "Radar Link", "Case Type", "Summary", "Claims", "Nature of Suit",
               "Practice Area", "Industry")
DECISIONS = ("PRIORITY", "REVIEW", "SKIP")
EXPERT_FIELDS = ("specialty", "relevant_experience", "question_to_evaluate")
TEXT_FIELDS = ("disputed_question", "supporting_case_fact", "amount_basis", "other_stakes_signal",
               "record_to_check", "reason")
PRIORITY_FIELDS = ("primary_expert", "disputed_question", "supporting_case_fact", "record_to_check")

MONEY_TEXT = re.compile(r"^\$?\s*(\d[\d,]*(?:\.\d+)?)$")
NUMBER_IN_TEXT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(thousand|million|billion|k|m|b)?\b", re.IGNORECASE)
SCALES = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "billion": 1e9, "b": 1e9}


def one_line(value: object) -> str:
    return " ".join(str(value or "").split())


def row_error(row: dict) -> str | None:
    """Why this sheet cannot be screened: the columns the prompt needs that it does not have."""

    missing = [field for field in CASE_FIELDS if field not in row]
    if missing:
        return f"read: no column: {', '.join(missing)}"
    return None


def screening_version(system: str, category: str, model: str) -> str:
    """Fingerprint of both prompts and the model, so a change in any of them screens again."""

    return prompt_version(f"{system}\n{category}\n{model}")


def build_messages(system: str, category: str, row: dict) -> list[dict]:
    """The shared prompt with the category's guidance after it, then one case as JSON."""

    case = {field: one_line(row.get(field)) for field in CASE_FIELDS}
    return [
        {"role": "system", "content": f"{system}\n\n{category}"},
        {"role": "user", "content": json.dumps(case, ensure_ascii=False, indent=1)},
    ]


def clean_expert(value: object) -> tuple[dict | None, bool]:
    """(expert, True) when it is null or complete, (None, False) when it is malformed."""

    if value is None:
        return None, True
    if not isinstance(value, dict):
        return None, False
    expert = {}
    for field in EXPERT_FIELDS:
        text = value.get(field)
        if not isinstance(text, str) or not text.strip():
            return None, False
        expert[field] = one_line(text)
    return expert, True


def clean_amount(value: object) -> tuple[float | int | None, bool]:
    """(amount, True) when it is null or a usable dollar amount, (None, False) when it is not."""

    if value is None:
        return None, True
    if isinstance(value, str):
        match = MONEY_TEXT.match(value.strip())
        if not match:
            return None, False
        value = float(match.group(1).replace(",", ""))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, False
    if not math.isfinite(value) or value < 0:
        return None, False
    if float(value).is_integer():
        return int(value), True
    return value, True


def clean_result(data: object, row: dict) -> tuple[dict | None, str | None]:
    """Check a parsed reply against the shape the prompt asks for. Returns (result, error).

    The case name and the link always come from the row: the model only copies them, and a wrong
    copy would put a result on another case.
    """

    if not isinstance(data, dict):
        return None, "validate: not a JSON object"

    decision = data.get("decision")
    if not isinstance(decision, str) or decision.strip().upper() not in DECISIONS:
        return None, "validate: decision is not PRIORITY, REVIEW or SKIP"

    result = {
        "case_name": one_line(row.get("Case Name")),
        "radar_link": one_line(row.get("Radar Link")),
        "decision": decision.strip().upper(),
    }

    for field in ("primary_expert", "secondary_expert"):
        expert, valid = clean_expert(data.get(field))
        if not valid:
            return None, f"validate: {field} is not a complete expert"
        result[field] = expert

    for field in TEXT_FIELDS:
        text = data.get(field)
        if text is not None and not isinstance(text, str):
            return None, f"validate: {field} is not text"
        result[field] = one_line(text) or None

    amount, valid = clean_amount(data.get("documented_amount_usd"))
    if not valid:
        return None, "validate: documented_amount_usd is not an amount"
    result["documented_amount_usd"] = amount

    if result["reason"] is None:
        return None, "validate: no reason"
    if result["decision"] == "PRIORITY":
        for field in PRIORITY_FIELDS:
            if result[field] is None:
                return None, f"validate: PRIORITY without {field}"
        if amount is None and result["other_stakes_signal"] is None:
            return None, "validate: PRIORITY without stakes"
    return result, None


def amounts_in_text(text: str) -> set[float]:
    """Every number in the text, with "$1.5 million" and "25k" written out."""

    amounts = set()
    for number, scale in NUMBER_IN_TEXT.findall(text):
        amount = float(number.replace(",", "")) * SCALES.get(scale.lower(), 1)
        amounts.add(round(amount, 2))
    return amounts


def result_flags(result: dict, row: dict) -> list[str]:
    """What a person should look at in a well formed result. Nothing is rejected for a flag."""

    flags = []
    amount = result["documented_amount_usd"]
    if amount is not None:
        if round(float(amount), 2) not in amounts_in_text(one_line(row.get("Summary"))):
            flags.append("amount not found in the row")
        if result["amount_basis"] is None:
            flags.append("amount without a basis")
    if result["decision"] != "SKIP" and not one_line(row.get("Summary")):
        flags.append("no summary in the row")
    if result["decision"] == "REVIEW" and result["record_to_check"] is None:
        flags.append("review names no record or fact")
    return flags
