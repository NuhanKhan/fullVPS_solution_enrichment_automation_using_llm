"""Which reply field carries the expert's fit label, read from the prompt's JSON structure."""

import json

EXPERT_FIT = "expert_fit"

# What a model writes when it has no label to give. Compared trimmed and lower-cased.
MISSING_SPELLINGS = ("", "null", "none", "n/a", "na", "undefined", "nan", "unknown")


def schema_after_return_heading(text: str) -> dict | None:
    """The first JSON object after a line that asks for the return structure or raw JSON only.

    A brace that does not start a JSON object (the return line "Start with { and end with }.")
    is passed over and the next one is tried.
    """

    decoder = json.JSONDecoder()
    lines = text.splitlines()
    for index, line in enumerate(lines):
        lowered = line.lower()
        if "return" in lowered and ("structure" in lowered or "json" in lowered):
            rest = "\n".join(lines[index:])
            start = rest.find("{")
            while start != -1:
                try:
                    schema, _ = decoder.raw_decode(rest[start:])
                except json.JSONDecodeError:
                    start = rest.find("{", start + 1)
                    continue
                if isinstance(schema, dict):
                    return schema
                start = rest.find("{", start + 1)
    return None


def required_fit_field(template: str, rule: dict | None) -> str | None:
    """The reply key the prompt asks for a fit label in, or None when it asks for no label.

    expert_fit comes first: a prompt with the shared key always reports a fit there, even when its
    lookup rule names another field. A prompt with its own fit field (Morhaim's morhaim_status) uses
    the rule's field, but only when the JSON structure really asks for that key. A word in the prose
    does not count, which is why the JSON structure is read instead of the whole text.
    """

    schema = schema_after_return_heading(template)
    if schema is None:
        return None
    if EXPERT_FIT in schema:
        return EXPERT_FIT
    field = (rule or {}).get("field")
    if field and field in schema:
        return field
    return None


def fit_is_missing(extract: dict, field: str | None) -> bool:
    """True when the fit label the expert requires is absent or one of the empty spellings.

    field is None for an expert whose prompt asks for no label, so nothing is ever missing there.
    A label that is not text is kept: only the empty spellings are treated as no answer.
    """

    if field is None:
        return False
    value = extract.get(field)
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return value.strip().lower() in MISSING_SPELLINGS
