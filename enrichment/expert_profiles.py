import json
from pathlib import Path

DEFAULT_PROFILES_PATH = "prompts/expert_profiles.json"

GROUPS = (
    "medical",
    "engineering",
    "premises_and_safety",
    "police_and_corrections",
    "technology_and_ip",
    "business_and_property",
    "animals_and_sports",
    "transportation",
)

REQUIRED_KEYS = ("specialty", "group", "accepts", "rejects", "draft")
MIN_ACCEPTS = 3
MAX_ACCEPTS = 12
MAX_REJECTS = 12
MAX_SPECIALTY_WORDS = 12


def validate_profiles(profiles: object) -> tuple[dict | None, str | None]:
    """Check every profile's shape. Returns (profiles, None) or (None, "profiles: ...")."""

    if not isinstance(profiles, dict):
        return None, "profiles: the top level is not an object"

    for key, profile in profiles.items():
        if not isinstance(profile, dict):
            return None, f"profile {key}: not an object"

        missing = [name for name in REQUIRED_KEYS if name not in profile]
        if missing:
            return None, f"profile {key}: missing {', '.join(missing)}"

        specialty = profile["specialty"]
        if not isinstance(specialty, str) or not specialty.strip():
            return None, f"profile {key}: specialty is not a non-empty string"
        if len(specialty.split()) > MAX_SPECIALTY_WORDS:
            return None, f"profile {key}: specialty has more than {MAX_SPECIALTY_WORDS} words"

        if profile["group"] not in GROUPS:
            return None, f"profile {key}: unknown group {profile['group']!r}"

        _, error = check_phrases(key, "accepts", profile["accepts"], MIN_ACCEPTS, MAX_ACCEPTS)
        if error:
            return None, error

        _, error = check_phrases(key, "rejects", profile["rejects"], 0, MAX_REJECTS)
        if error:
            return None, error

        if not isinstance(profile["draft"], bool):
            return None, f"profile {key}: draft is not a boolean"

    return profiles, None


def check_phrases(key: str, name: str, phrases: object, minimum: int, maximum: int) -> tuple[bool | None, str | None]:
    """A profile list holds a set number of non-empty strings."""

    if not isinstance(phrases, list):
        return None, f"profile {key}: {name} is not a list"
    if len(phrases) < minimum or len(phrases) > maximum:
        return None, f"profile {key}: {name} has {len(phrases)} entries, expected {minimum} to {maximum}"
    for phrase in phrases:
        if not isinstance(phrase, str) or not phrase.strip():
            return None, f"profile {key}: {name} has a blank or non-text entry"
    return True, None


def load_profiles(path: str = DEFAULT_PROFILES_PATH) -> tuple[dict | None, str | None]:
    """Read and validate the profiles file. Returns (profiles, None) or (None, "profiles: ...")."""

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"profiles: read {path}: {exc}"

    try:
        profiles = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"profiles: parse {path}: {exc}"

    return validate_profiles(profiles)
