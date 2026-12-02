import logging

from openai import OpenAI

from enrichment.config import (
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    READER_MAX_TOKENS,
    READER_MODEL,
    READER_PROMPT_PATH,
    READER_SUMMARY_MIN_CHARS,
)
from enrichment.extract import clean_attorneys, reply_keys_hint, unwrap_reply
from enrichment.llm import chat, empty_meta, parse_json_response
from enrichment.prompt_template import fill_template, load_prompt, prompt_version

# The top level of one reading, in the order the prompt asks for it. A reply with another key is
# left as it came; only the keys the reader writes are named here, and the test keeps the prompt
# and this list together.
READING_KEYS = (
    "case_name_short",
    "court",
    "state",
    "date_filed",
    "plaintiffs",
    "defendants",
    "attorneys",
    "plaintiff_firm",
    "claim_amount",
    "claims",
    "setting",
    "what_happened",
    "injury_or_loss",
    "key_issues",
    "summary",
)

ATTORNEY_KEYS = ("first_name", "last_name", "email", "phone", "address", "firm", "side")

SIDES = ("plaintiff", "defendant", "other", "unknown")
LIST_FIELDS = ("plaintiffs", "defendants", "claims", "key_issues")


def load_reader_prompt(path: str = READER_PROMPT_PATH) -> tuple[str | None, str | None]:
    """Read the reader prompt. Returns (text, None) or (None, "prompt: ...")."""

    text, error = load_prompt(path)
    if error:
        return None, f"prompt: {error}"
    return text, None


def build_reader_prompt(template: str, text: str) -> tuple[str | None, str | None]:
    """Fill the complaint text into the reader prompt. The text is the only value it takes."""

    return fill_template(template, {"pdf_text": text})


def reader_version(template: str, model: str = READER_MODEL) -> str:
    """Fingerprint of the reader prompt and model. A changed word or model is a new reading."""

    return prompt_version(f"reader\n{template}\n{model}")


def clean_reader_attorneys(attorneys: list[dict]) -> list[dict]:
    """Clean the attorney list and give every entry a known side, unknown when it is not one."""

    cleaned = []
    for attorney in clean_attorneys(attorneys):
        side = attorney.get("side")
        if isinstance(side, str) and side.strip().lower() in SIDES:
            normalized = side.strip().lower()
        else:
            normalized = "unknown"
        cleaned.append({**attorney, "side": normalized})
    return cleaned


def validate_reading(data: dict) -> tuple[dict | None, str | None]:
    """Check one reading. Never modifies the input.

    Only an unusable attorney list or a summary shorter than the minimum is an error. A list that
    is not a list becomes empty, so one odd field does not throw away a paid reading.
    """

    attorneys = data.get("attorneys")
    if not isinstance(attorneys, list):
        return (None, f"attorneys is missing or not a list {reply_keys_hint(data)}")

    for attorney in attorneys:
        if not isinstance(attorney, dict):
            return (None, "an attorney entry is not an object")

    reading = {**data, "attorneys": clean_reader_attorneys(attorneys)}
    for name in LIST_FIELDS:
        if not isinstance(reading.get(name), list):
            reading[name] = []

    summary = reading.get("summary")
    if not isinstance(summary, str) or len(summary.strip()) < READER_SUMMARY_MIN_CHARS:
        return (None, "summary is missing or too short")
    reading["summary"] = summary.strip()

    return (reading, None)


def read_case(client: OpenAI, template: str, text: str) -> tuple[dict | None, float, dict, str | None]:
    """Read one complaint. Returns (reading, cost, meta, None) or (None, cost, meta, error).

    Cost is filled even on a parse or validate error, because the call was already paid for.
    """

    prompt, error = build_reader_prompt(template, text)
    if error:
        return (None, 0.0, empty_meta(), f"prompt: {error}")

    content, cost, meta, error = chat(
        client, READER_MODEL, [{"role": "user", "content": prompt}], json_mode=True,
        provider=EXTRACT_PROVIDER, provider_names=EXTRACT_PROVIDER_NAMES,
        max_tokens=READER_MAX_TOKENS,
    )
    if error:
        return (None, cost, meta, f"llm: {error}")

    data, error = parse_json_response(content)
    if error:
        return (None, cost, meta, f"parse: {error}")

    data, wrapper = unwrap_reply(data)
    if wrapper:
        logging.info(f"reading was wrapped in '{wrapper}', the reading inside was used")

    reading, error = validate_reading(data)
    if error:
        return (None, cost, meta, f"reader: {error}")

    return (reading, cost, meta, None)
