"""The claims filter: which complaints of a tab the sheet itself says can fit.

The rules live in prompts/claims_filters.json, one entry per expert. A row is read when its Claims
say nothing, when a word of the expert's field appears in one of its text columns, or when one of its
claims is a read claim. A row whose claim is a skip claim is left out. Any other claimed row is read
for its native text only, so an unlikely scan is never paid for.
"""

import json

from enrichment.config import CLAIMS_FILTERS_PATH

FILTER_KEYS = ("text_columns", "read_words", "read_claims", "skip_claims")
OPTIONAL_EMPTY_KEYS = ("read_claims", "skip_claims")
CLAIMS_COLUMN = "Claims"

READ = "read"
NATIVE_ONLY = "native_only"
LEAVE_OUT = "leave_out"


def load_claims_filter(expert: str, path: str = CLAIMS_FILTERS_PATH) -> tuple[dict | None, str | None]:
    """The expert's filter, or "claims: ..." when the file is missing or the entry is not usable."""

    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return (None, f"claims: {path}: {exc}")

    if not isinstance(data, dict):
        return (None, f"claims: {path} does not hold an object")
    if expert not in data:
        return (None, f"claims: no filter for expert {expert!r} in {path}")

    entry = data[expert]
    if not isinstance(entry, dict):
        return (None, f"claims: {expert}: the entry is not an object")

    for key in entry:
        if key not in FILTER_KEYS:
            return (None, f"claims: {expert}: unknown key {key!r}")
    for key in FILTER_KEYS:
        if key not in entry:
            return (None, f"claims: {expert}: missing {key}")
        if not usable_list(entry[key], may_be_empty=key in OPTIONAL_EMPTY_KEYS):
            return (None, f"claims: {expert}: {key} must be a list of non-blank strings")

    return ({key: list(entry[key]) for key in FILTER_KEYS}, None)


def usable_list(value: object, may_be_empty: bool) -> bool:
    """True for a list of non-blank strings, empty only when the key allows it."""

    if not isinstance(value, list):
        return False
    if not value:
        return may_be_empty
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return False
    return True


def claims_of(row: dict) -> list[str]:
    """The Claims cell split at semicolons, stripped, blanks left out."""

    return [claim.strip() for claim in str(row.get(CLAIMS_COLUMN, "")).split(";") if claim.strip()]


def claims_lane(row: dict, claims_filter: dict) -> str:
    """One of "read", "native_only" or "leave_out" for this row.

    The order matters: a read word beats any claim, a read claim beats a skip claim, and only then
    does a skip claim leave the row out.
    """

    claims = claims_of(row)
    if not claims:
        return READ

    text = " ".join(str(row.get(column, "")) for column in claims_filter["text_columns"]).lower()
    for word in claims_filter["read_words"]:
        if word.lower() in text:
            return READ

    for claim in claims:
        if claim in claims_filter["read_claims"]:
            return READ

    for claim in claims:
        if claim in claims_filter["skip_claims"]:
            return LEAVE_OUT

    return NATIVE_ONLY
