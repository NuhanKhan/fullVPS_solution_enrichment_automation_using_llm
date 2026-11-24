import math

from openai import OpenAI

from enrichment.config import (
    ESTIMATED_COST_PER_MATCH,
    EXTRACT_PROVIDER,
    EXTRACT_PROVIDER_NAMES,
    MATCH_APART,
    MATCH_MAX_MATCHES,
    MATCH_MAX_TOKENS,
    MATCH_MODEL,
)
from enrichment.llm import chat, empty_meta, parse_json_response
from enrichment.prompt_template import fill_template, load_prompt, prompt_version

SYSTEM_PROMPT_PATH = "prompts/matchmaker_system.txt"
USER_PROMPT_PATH = "prompts/matchmaker_user.txt"

MATCH_FITS = ("strong_fit", "possible_fit")
DROPPED_NAMES = ("unknown_expert", "bad_fit", "repeated")
REASON_MAX_CHARS = 300


def profiles_text(profiles: dict) -> str:
    """One compact line per expert, sorted by key, so the same profiles give the same bytes."""

    lines = []
    for key in sorted(profiles):
        profile = profiles[key]
        accepts = "; ".join(profile["accepts"])
        rejects = "; ".join(profile["rejects"]) if profile["rejects"] else "none"
        lines.append(
            f"{key} | specialty: {profile['specialty']} | accepts: {accepts} | rejects: {rejects}"
        )
    return "\n".join(lines)


def empty_dropped() -> dict:
    return {name: 0 for name in DROPPED_NAMES}


def confidence_value(value: object) -> int:
    """A whole number from 0 to 100. A missing or odd value is 0."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if math.isnan(value):
        return 0
    number = int(value)
    if number < 0:
        return 0
    if number > 100:
        return 100
    return number


def reason_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:REASON_MAX_CHARS]


def parse_matches(reply: str, keys: object, max_matches: int) -> tuple[list[dict] | None, dict, str | None]:
    """Read the matchmaker's JSON reply. Returns (matches, dropped, None) or (None, dropped, error).

    Unknown experts, fits other than strong_fit and possible_fit, and a repeated expert are dropped
    and counted. Order is kept and a longer list is cut at max_matches.
    """

    data, error = parse_json_response(reply)
    if error:
        return None, empty_dropped(), f"match: {error}"

    raw = data.get("matches")
    if not isinstance(raw, list):
        return None, empty_dropped(), "match: matches is missing or not a list"

    dropped = empty_dropped()
    matches = []
    seen = set()

    for entry in raw:
        if len(matches) >= max_matches:
            break
        if not isinstance(entry, dict):
            dropped["bad_fit"] += 1
            continue

        expert = entry.get("expert")
        if not isinstance(expert, str) or expert not in keys:
            dropped["unknown_expert"] += 1
            continue

        fit = entry.get("fit")
        if fit not in MATCH_FITS:
            dropped["bad_fit"] += 1
            continue

        if expert in seen:
            dropped["repeated"] += 1
            continue

        seen.add(expert)
        matches.append({
            "expert": expert,
            "fit": fit,
            "confidence": confidence_value(entry.get("confidence")),
            "reason": reason_text(entry.get("reason")),
        })

    return matches, dropped, None


def match_version(prompts: dict, profiles: dict, model: str = MATCH_MODEL,
                  max_matches: int = MATCH_MAX_MATCHES) -> str:
    """Short fingerprint of everything that changes the answer: both prompts, profiles, model, limit."""

    parts = [prompts["system"], prompts["user"], profiles_text(profiles), model, str(max_matches)]
    return prompt_version("\n".join(parts))


def load_match_prompts(system_path: str = SYSTEM_PROMPT_PATH,
                       user_path: str = USER_PROMPT_PATH) -> tuple[dict | None, str | None]:
    """Read the system and user prompt files. Returns (prompts, None) or (None, "prompt: ...")."""

    system, error = load_prompt(system_path)
    if error:
        return None, f"prompt: {error}"

    user, error = load_prompt(user_path)
    if error:
        return None, f"prompt: {error}"

    return {"system": system, "user": user}, None


def match_case(client: OpenAI, prompts: dict, profiles: dict, summary: str) -> tuple[list[dict] | None, float, dict, str | None]:
    """Ask which experts fit one complaint summary. Returns (matches, cost, meta, None) or
    (None, cost, meta, error).

    Only the summary is sent. The system message holds the profiles and is identical for every
    case, so a provider can cache it. Cost is filled even on a parse error, because the call was
    already paid for. meta also holds the dropped counts for the store and the report.
    """

    system, error = fill_template(
        prompts["system"],
        {"profiles": profiles_text(profiles), "max_matches": MATCH_MAX_MATCHES},
    )
    if error:
        return None, 0.0, empty_meta(), f"prompt: {error}"

    user, error = fill_template(prompts["user"], {"summary": summary})
    if error:
        return None, 0.0, empty_meta(), f"prompt: {error}"

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    content, cost, meta, error = chat(
        client, MATCH_MODEL, messages, json_mode=True, provider=EXTRACT_PROVIDER,
        provider_names=EXTRACT_PROVIDER_NAMES, max_tokens=MATCH_MAX_TOKENS,
    )
    if error:
        meta["dropped"] = empty_dropped()
        return None, cost, meta, f"llm: {error}"

    matches, dropped, error = parse_matches(content, profiles.keys(), MATCH_MAX_MATCHES)
    meta["dropped"] = dropped
    if error:
        return None, cost, meta, error

    return matches, cost, meta, None


class DeepSeekEngine:
    """The chat matchmaker behind the same interface as the Jev engine."""

    def __init__(self, client, prompts: dict, profiles: dict):
        self.client = client
        self.prompts = prompts
        self.profiles = profiles
        self.name = "deepseek"
        self.estimated_cost = ESTIMATED_COST_PER_MATCH
        self.version = match_version(prompts, profiles)
        self.apart = MATCH_APART

    def ask(self, case: dict) -> tuple[list[dict] | None, float, dict, str | None]:
        """Ask which experts fit one case. Only the summary is sent."""

        return match_case(self.client, self.prompts, self.profiles, case["summary"])

    def predictions(self, entry: dict) -> list[dict]:
        return entry.get("matches") or []

    def unknown(self, entry: dict) -> list[str]:
        return []
