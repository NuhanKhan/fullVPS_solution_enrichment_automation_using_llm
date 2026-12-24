import json
import math
from pathlib import Path

from enrichment.config import (
    ESTIMATED_COST_PER_JEV_MATCH,
    JEV_PROVIDER,
    JEV_PROVIDER_NAMES,
    JEV_TIMEOUT,
    MATCH_APART,
)
from enrichment.decisions import ask_decisions
from enrichment.prompt_template import fill_template, prompt_version

JEV_QUESTION_PATH = "prompts/jev_question.json"
LEVELS = 3
SUM_TOLERANCE = 0.05


def load_jev_question(path: str = JEV_QUESTION_PATH) -> tuple[dict | None, str | None]:
    """Read and validate the score question template. Returns (question, None) or (None, error)."""

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"prompt: read {path}: {exc}"

    try:
        question = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"prompt: parse {path}: {exc}"

    if not isinstance(question, dict):
        return None, "prompt: the question file is not an object"

    instructions = question.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return None, "prompt: instructions is not a non-empty string"

    levels = question.get("levels")
    if not isinstance(levels, list) or len(levels) != LEVELS:
        return None, f"prompt: levels must be a list of {LEVELS} texts"
    for level in levels:
        if not isinstance(level, str) or not level.strip():
            return None, "prompt: a level is blank or not text"

    return question, None


def instruction_text(profile: dict, template: str) -> str:
    """Fill the question template for one expert. A profile with no rejects loses that line."""

    values = {
        "specialty": profile["specialty"],
        "accepts": "; ".join(profile["accepts"]),
    }

    if profile["rejects"]:
        values["rejects"] = "; ".join(profile["rejects"])
        text = template
    else:
        text = "\n".join(line for line in template.split("\n") if "{{rejects}}" not in line)

    filled, error = fill_template(text, values)
    if error:
        raise ValueError(error)
    return filled


def short_instruction_text(profile: dict, template: str) -> str:
    """The question for an expert known only by a title and maybe a bio. Without a bio that line is gone."""

    values = {"specialty": profile["specialty"]}
    if profile["about"]:
        values["about"] = profile["about"]
    else:
        template = "\n".join(line for line in template.split("\n") if "{{about}}" not in line)
    filled, error = fill_template(template, values)
    if error:
        raise ValueError(error)
    return filled


def build_questions(profiles: dict, question: dict) -> dict:
    """One score question per expert, sorted by key, so the same input gives the same bytes."""

    questions = {}
    for key in sorted(profiles):
        profile = profiles[key]
        if "about" in profile:
            instructions = short_instruction_text(profile, question["short_instructions"])
        else:
            instructions = instruction_text(profile, question["instructions"])
        questions[key] = {
            "type": "score",
            "instructions": instructions,
            "criteria": list(question["levels"]),
        }
    return questions


def probability(value: object) -> float | None:
    """A number from 0 to 1, or None when the value is odd."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if value < 0.0 or value > 1.0:
        return None
    return float(value)


def read_probabilities(answer: object) -> list[float] | None:
    """The three level probabilities of one score answer, or None when the answer is unusable."""

    if not isinstance(answer, dict) or answer.get("type") != "score":
        return None

    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, dict):
        return None

    values = []
    for level in ("0", "1", "2"):
        value = probability(probabilities.get(level))
        if value is None:
            return None
        values.append(value)

    if abs(sum(values) - 1.0) > SUM_TOLERANCE:
        return None
    return values


def parse_scores(answers: dict, keys: object) -> tuple[dict | None, list[str], str | None]:
    """Read the probability per expert. Returns (scores, unknown, None) or (None, unknown, error).

    A refusal, a missing expert, or probabilities that are not three numbers from 0 to 1 that add
    up to about 1 make that expert unknown. No usable expert at all is an error.
    """

    scores = {}
    unknown = []
    for expert in sorted(keys):
        values = read_probabilities(answers.get(expert))
        if values is None:
            unknown.append(expert)
            continue
        scores[expert] = values

    if not scores:
        return None, unknown, "jev: no usable expert"
    return scores, unknown, None


def reaches_cutoff(found: float, cutoff: float) -> bool:
    """True when p1 + p2 reaches the cut-off, with the float addition noise rounded away."""

    return round(found, 9) >= cutoff


def predictions_from_scores(scores: dict, fit_threshold: float, strong_threshold: float,
                            max_matches: int, apart: dict, strong_only: frozenset = frozenset(),
                            named: list[str] | tuple = ()) -> list[dict]:
    """Turn stored probabilities into a ranked match list at the chosen thresholds.

    An expert in apart is predicted when p1 + p2 reaches ITS cut-off, whatever fit_threshold says;
    below it the expert appears nowhere. The others are predicted when p1 + p2 reaches
    fit_threshold. Strong when p2 reaches strong_threshold. Best first by p1 + 2 * p2, the same
    value by key, then cut at max_matches. Apart experts take no place and do not count in
    max_matches; those predicted are added after the ranked list, sorted by key, with "apart": True.

    strong_only holds the experts no prompt judges afterwards: a possible match does not name them,
    unless the screening of this case did (named). Named experts come first in the ranking.
    """

    ranked = []
    added_apart = []
    for expert, probabilities in scores.items():
        found = probabilities[1] + probabilities[2]
        cutoff = apart.get(expert)
        if cutoff is None:
            if found < fit_threshold:
                continue
        elif not reaches_cutoff(found, cutoff):
            continue

        fit = "strong_fit" if probabilities[2] >= strong_threshold else "possible_fit"
        if expert in strong_only and fit != "strong_fit" and expert not in named:
            continue
        entry = {
            "expert": expert,
            "fit": fit,
            "confidence": round(100 * found),
            "reason": "",
        }
        if cutoff is not None:
            added_apart.append({**entry, "apart": True})
            continue
        ranked.append((expert not in named, -probabilities[1] - 2 * probabilities[2], expert, fit, found))

    ranked.sort()

    predictions = []
    for _not_named, _rank, expert, fit, found in ranked[:max_matches]:
        predictions.append({
            "expert": expert,
            "fit": fit,
            "confidence": round(100 * found),
            "reason": "",
            "apart": False,
        })

    added_apart.sort(key=lambda entry: entry["expert"])
    predictions.extend(added_apart)
    return predictions


def jev_version(profiles: dict, question: dict, model: str,
                reader_version: str | None = None) -> str:
    """Fingerprint of the engine, the model and the questions. Thresholds are not in it.

    With reader_version, the fingerprint also holds the reader's version, so the expert summary
    and the neutral reading of one case are two stored answers and never overwrite each other.
    """

    questions = build_questions(profiles, question)
    parts = ["jev", model, json.dumps(questions, sort_keys=True, separators=(",", ":"))]
    if reader_version:
        parts.append(f"reader {reader_version}")
    return prompt_version("\n".join(parts))


class JevEngine:
    """The Jev decision model behind the same interface as the DeepSeek matchmaker."""

    def __init__(self, session, api_key: str, model: str, question: dict, profiles: dict,
                 fit_threshold: float, strong_threshold: float, max_matches: int,
                 apart: dict = MATCH_APART, summary_mode: str = "expert",
                 reader_version: str | None = None,
                 estimated_cost: float = ESTIMATED_COST_PER_JEV_MATCH,
                 strong_only: frozenset = frozenset()):
        self.session = session
        self.api_key = api_key
        self.model = model
        self.question = question
        self.profiles = profiles
        self.fit_threshold = fit_threshold
        self.strong_threshold = strong_threshold
        self.max_matches = max_matches
        self.apart = apart
        self.summary_mode = summary_mode
        self.name = "jev"
        self.estimated_cost = estimated_cost
        self.strong_only = strong_only
        self.version = jev_version(profiles, question, model, reader_version)

    def case_summary(self, case: dict) -> str:
        """The summary sent for one case: the expert's own, or the neutral reading's."""

        if self.summary_mode == "reader":
            return case["reader_summary"]
        return case["summary"]

    def ask(self, case: dict) -> tuple[list[dict] | None, float, dict, str | None]:
        """Ask the probability per expert for one case. Only the summary is sent."""

        state = {"complaint_summary": self.case_summary(case)}
        questions = build_questions(self.profiles, self.question)
        answers, cost, meta, error = ask_decisions(
            self.session, self.api_key, self.model, state, questions,
            JEV_PROVIDER, JEV_PROVIDER_NAMES, JEV_TIMEOUT,
        )
        if error:
            return None, cost, meta, error

        scores, unknown, error = parse_scores(answers, self.profiles.keys())
        if error:
            return None, cost, meta, error

        matches = predictions_from_scores(
            scores, self.fit_threshold, self.strong_threshold, self.max_matches, self.apart,
            self.strong_only,
        )
        meta["raw"] = {"scores": scores, "unknown": unknown}
        meta["dropped"] = {"unknown_expert": len(unknown), "bad_fit": 0, "repeated": 0}
        return matches, cost, meta, None

    def predictions(self, entry: dict, named: list[str] | tuple = ()) -> list[dict]:
        """Predictions made from the stored probabilities. named: the experts the case's screening named."""

        raw = entry.get("raw") or {}
        scores = raw.get("scores") or {}
        return predictions_from_scores(
            scores, self.fit_threshold, self.strong_threshold, self.max_matches, self.apart,
            self.strong_only, named,
        )

    def unknown(self, entry: dict) -> list[str]:
        raw = entry.get("raw") or {}
        return list(raw.get("unknown") or [])
