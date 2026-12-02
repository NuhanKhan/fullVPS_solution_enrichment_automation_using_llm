import logging
import re

from openai import OpenAI

from enrichment.config import (
    EXTRACT_MAX_TOKENS,
    EXTRACT_MODEL,
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    REPLY_WRAPPER_KEYS,
)
from enrichment.fit_field import fit_is_missing
from enrichment.llm import chat, empty_meta, parse_json_response
from enrichment.prompt_template import fill_template

OPENER_PLACEHOLDER = "{{opener_number}}"

# A reply key made of plain ASCII letters, digits and underscores. Anything else may hold a name
# from the document, so it never goes into a log line or a sheet cell.
PLAIN_KEY = re.compile(r"^[A-Za-z0-9_]+$")
KEY_HINT_COUNT = 6
KEY_HINT_LENGTH = 30
# A short type value such as json_object. No spaces, so it cannot hold a name from the document.
SHORT_TYPE_VALUE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")


def pick_opener(row_index: int) -> int:
    """Alternate the two outreach openers by row, so reruns give the same sentence."""

    if row_index % 2 == 0:
        return 2
    return 1


def build_extract_prompt(template: str, text: str, row_index: int) -> tuple[str | None, str | None]:
    """Fill the complaint text, and the opener only for prompts that use it.

    Half of the production prompts have no opener placeholder. fill_template stays strict about
    unused values, which is what catches a typo, so the value is passed only when it is used.
    """

    values = {"pdf_text": text}
    if OPENER_PLACEHOLDER in template:
        values["opener_number"] = pick_opener(row_index)
    return fill_template(template, values)


def clean_attorneys(attorneys: list[dict]) -> list[dict]:
    """Drop entries with no name and no email, keep one attorney per email address."""

    cleaned = []
    seen_emails = set()

    for attorney in attorneys:
        email = (attorney.get("email") or "").strip().lower()
        has_name = bool(attorney.get("first_name") or attorney.get("last_name"))

        if not email and not has_name:
            continue
        if email and email in seen_emails:
            continue
        if email:
            seen_emails.add(email)

        cleaned.append({**attorney, "email": email or None})

    return cleaned


def one_liner_warning(one_liner: object) -> str | None:
    """A problem with the one-liner is a warning, not an error: the rest of the paid extraction is still good."""

    if not isinstance(one_liner, str) or not one_liner.strip():
        return "outreach_one_liner is blank"
    if "[CASE_NAME]" in one_liner:
        return "outreach_one_liner still contains [CASE_NAME]"
    return None


def value_shape(value: object) -> str:
    """The kind and size of a value, never the value itself."""

    if value is None:
        return "null"
    if isinstance(value, str):
        return f"text {len(value)} chars"
    if isinstance(value, dict):
        return f"object {len(value)} keys"
    if isinstance(value, list):
        return f"list {len(value)} items"
    return type(value).__name__


def reply_keys_hint(data: dict) -> str:
    """The first plain top-level keys of a reply, for finding why its shape came back wrong.

    A short plain type value is shown (type=json_object), and a wrapper key shows the kind and
    size of its value, so a wrapped or stub reply says what it was without any of its content.
    """

    keys = []
    for key in data:
        if isinstance(key, str) and PLAIN_KEY.match(key):
            keys.append(key)
    keys.sort()

    if not keys:
        return "(no keys)"

    shown = []
    for key in keys[:KEY_HINT_COUNT]:
        value = data[key]
        if key == "type" and isinstance(value, str) and SHORT_TYPE_VALUE.match(value):
            shown.append(f"type={value}")
        elif key in REPLY_WRAPPER_KEYS:
            shown.append(f"{key}={value_shape(value)}")
        else:
            shown.append(key[:KEY_HINT_LENGTH])
    return f"(keys: {', '.join(shown)})"


def unwrap_reply(data: dict) -> tuple[dict, str | None]:
    """The answer inside a reply wrapped as {"type": ..., <wrapper>: answer}, and the wrapper's name.

    The inner answer may be an object or a JSON text. It is used only when it holds attorneys, the
    key every answer has. Any other reply comes back unchanged with None.
    """

    if "type" not in data or len(data) != 2:
        return (data, None)

    for key in REPLY_WRAPPER_KEYS:
        if key not in data:
            continue
        inner = data[key]
        if isinstance(inner, str):
            inner, error = parse_json_response(inner)
            if error:
                return (data, None)
        if isinstance(inner, dict) and "attorneys" in inner:
            return (inner, key)
        return (data, None)

    return (data, None)


def validate_extract(data: dict) -> tuple[dict | None, str | None]:
    """Check the reply shape and clean the attorney list. Never modifies the input.

    Only an unusable shape is an error. A bad one-liner is written to extract_warning and the data is kept.
    """

    attorneys = data.get("attorneys")
    if not isinstance(attorneys, list):
        return (None, f"attorneys is missing or not a list {reply_keys_hint(data)}")

    for attorney in attorneys:
        if not isinstance(attorney, dict):
            return (None, "an attorney entry is not an object")

    warning = one_liner_warning(data.get("outreach_one_liner"))

    return ({**data, "attorneys": clean_attorneys(attorneys), "extract_warning": warning}, None)


def extract_case(client: OpenAI, template: str, text: str, row_index: int,
                 fit_field: str | None = None) -> tuple[dict | None, float, dict, str | None]:
    """Send the complaint text with the expert prompt. Returns (extract, cost, meta, None) or
    (None, cost, meta, error).

    Cost is filled even on a parse or validate error, because the call was already paid for.
    A reply without the fit label its prompt asks for is a validate error, not a saved answer, so
    the row can be retried and the people using the output never get a row with no label.
    """

    prompt, error = build_extract_prompt(template, text, row_index)
    if error:
        return (None, 0.0, empty_meta(), f"prompt: {error}")

    content, cost, meta, error = chat(client, EXTRACT_MODEL, [{"role": "user", "content": prompt}],
                                      json_mode=True, provider=EXTRACT_PROVIDER,
                                      provider_names=EXTRACT_PROVIDER_NAMES, max_tokens=EXTRACT_MAX_TOKENS)
    if error:
        return (None, cost, meta, f"llm: {error}")

    data, error = parse_json_response(content)
    if error:
        return (None, cost, meta, f"parse: {error}")

    data, wrapper = unwrap_reply(data)
    if wrapper:
        logging.info(f"reply was wrapped in '{wrapper}', the answer inside was used")

    extract, error = validate_extract(data)
    if error:
        return (None, cost, meta, f"validate: {error}")

    if fit_is_missing(extract, fit_field):
        return (None, cost, meta, f"validate: {fit_field} is missing")

    return (extract, cost, meta, None)
