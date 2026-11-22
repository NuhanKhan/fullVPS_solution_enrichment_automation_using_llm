import json
import re

# n8n treats these as blank once trimmed and lower-cased
BLANK_ONE_LINERS = ("", "null", "n/a", "na", "none", "undefined", "nan")

# A leftover prompt placeholder such as [CASE_NAME] or [DEFENDANT_NAME]
PLACEHOLDER = re.compile(r"\[[A-Z][A-Z_ ]{2,}\]")

# Drafting instructions the model sometimes copies instead of the real line
TEMPLATE_MARKERS = ("generate_", "extract_real", "write_a_")

MIN_ONE_LINER_LENGTH = 15

# The first field with text becomes the issue named in the built line
ISSUE_FIELDS = ("primary_technical_issue", "primary_issue", "primary_failure_type", "primary_causation_issue")

DEFAULT_RULE_KEYS = ("openers", "tail", "generic_issue", "generic_suits")

ANGLE_PLACEHOLDER = "{angle}"

FALLBACK_WARNING = "outreach_one_liner was blank, filled from the fallback"


def clean_text(value: object) -> str:
    """The value as trimmed text, or "" when it is missing."""

    if value is None:
        return ""
    return str(value).strip()


def is_unusable_one_liner(value: object) -> bool:
    """True for a blank one-liner or one the model left as a placeholder or drafting note."""

    if not isinstance(value, str):
        return True

    text = value.strip()
    if text.lower() in BLANK_ONE_LINERS:
        return True
    if PLACEHOLDER.search(text):
        return True

    lowered = text.lower()
    for marker in TEMPLATE_MARKERS:
        if marker in lowered:
            return True

    if text.startswith("..."):
        return True
    return len(text) < MIN_ONE_LINER_LENGTH


def pick_opener(rules: dict, row_index: int) -> str:
    """Alternate the openers by row, so reruns give the same sentence."""

    openers = rules["openers"]
    return openers[row_index % len(openers)]


def case_name(extract: dict) -> str:
    name = clean_text(extract.get("case_name_short")).replace("_", " ")
    return name or "this matter"


def issue_text(extract: dict, rules: dict) -> str:
    """The first issue field with text, then a specific nature of suit, then the expert's generic issue."""

    for field in ISSUE_FIELDS:
        value = clean_text(extract.get(field))
        if value:
            return value.replace("_", " ")

    suit = clean_text(extract.get("nature_of_suit"))
    generic_suits = [clean_text(item).lower() for item in rules.get("generic_suits", [])]
    if suit and suit.lower() not in generic_suits:
        return suit.replace("_", " ")

    return rules["generic_issue"]


def build_fallback_one_liner(extract: dict, row_index: int, rules: dict) -> str:
    """Build the line n8n would build for this row. Berkowitz style entries use the angle template."""

    opener = pick_opener(rules, row_index)
    name = case_name(extract)

    if "angle_template" in rules:
        suit = clean_text(extract.get("nature_of_suit")).lower()
        angle = rules["angle_by_suit"].get(suit, rules["default_angle"])
        template = rules["angle_template"].replace(ANGLE_PLACEHOLDER, angle)
        return f"{opener} {name} {template}"

    issue = issue_text(extract, rules)
    if extract.get("expert_fit") == "not_fit":
        return f"{opener} {name} involving {issue}."
    return f"{opener} {name} involving {issue} {rules['tail']}"


def resolve_one_liner(extract: dict, row_index: int, rules: dict) -> tuple[str, bool]:
    """The model's line when usable, otherwise the built one. Returns (one-liner, used fallback)."""

    one_liner = extract.get("outreach_one_liner")
    if not is_unusable_one_liner(one_liner):
        return (one_liner, False)
    return (build_fallback_one_liner(extract, row_index, rules), True)


def load_fallbacks(path: str) -> tuple[dict | None, str | None]:
    """Read the per-expert fallback rules. Returns (all rules, None) or (None, error)."""

    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        return (None, str(exc))

    if not isinstance(data, dict):
        return (None, "fallbacks file is not a JSON object")

    default = data.get("default")
    if not isinstance(default, dict):
        return (None, "fallbacks file has no default rules")
    for key in DEFAULT_RULE_KEYS:
        if key not in default:
            return (None, f"default rules have no {key}")

    return (data, None)


def rules_for_expert(fallbacks: dict, expert: str) -> dict:
    """The expert's own rules, or the default rules when the file has none for that expert."""

    return fallbacks.get(expert) or fallbacks["default"]
