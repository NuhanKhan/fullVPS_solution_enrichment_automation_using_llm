import math
import re
from collections import Counter

MIN_SCORE = 0.5
STRONG_SCORE = 2.0
TOP = 5
REJECT_PENALTY = 1.0

WORD_PATTERN = re.compile(r"[a-z]{4,}")

STOP_WORDS = frozenset({
    "about", "above", "according", "after", "against", "alleged", "alleges", "also",
    "although", "another", "because", "before", "being", "between", "both", "case",
    "claim", "complaint", "could", "court", "defendant", "defendants", "during",
    "each", "from", "have", "having", "however", "into", "itself", "more", "most",
    "must", "only", "other", "plaintiff", "plaintiffs", "several", "shall", "should",
    "since", "some", "such", "than", "that", "their", "them", "then", "there",
    "these", "they", "this", "those", "through", "under", "upon", "were", "what",
    "when", "where", "which", "while", "with", "within", "would",
})


def words(text: str) -> set[str]:
    """Lower-case words of four or more letters, without the stop words."""

    return {word for word in WORD_PATTERN.findall(text.lower()) if word not in STOP_WORDS}


def profile_words(profile: dict) -> set[str]:
    """The Specialty and accepts phrases, as one set of words."""

    return words(" ".join([profile["specialty"], *profile["accepts"]]))


def case_text(case: dict) -> str:
    return " ".join(part for part in (case.get("summary"), case.get("nature_of_suit")) if part)


def document_frequencies(profile_sets: dict[str, set[str]]) -> Counter:
    """How many profiles mention each word, the inverse of the scoring weight."""

    frequencies = Counter()
    for word_set in profile_sets.values():
        frequencies.update(word_set)
    return frequencies


def score_profile(case_words: set[str], profile_set: set[str], frequencies: Counter, profile_count: int) -> float:
    """Sum the inverse document frequency of every word the case and profile share."""

    score = 0.0
    for word in case_words:
        if word not in profile_set:
            continue
        score += math.log((profile_count + 1) / frequencies[word])
    return score


def predict(case: dict, profiles: dict, min_score: float, top: int) -> list[dict]:
    """Rank profiles by word overlap with the case. The floor the AI matchmaker has to beat.

    Same score is broken by expert key, so the result never depends on dict order. A returned
    entry is {"expert", "fit", "score"}; fit is strong_fit at STRONG_SCORE or above.
    """

    profile_sets = {key: profile_words(profile) for key, profile in profiles.items()}
    frequencies = document_frequencies(profile_sets)
    profile_count = len(profile_sets)
    case_words = words(case_text(case))
    lowered_text = " ".join(case_text(case).lower().split())

    scored = []
    for key, profile_set in profile_sets.items():
        score = score_profile(case_words, profile_set, frequencies, profile_count)
        for phrase in profiles[key]["rejects"]:
            normalized = " ".join(phrase.lower().split())
            if normalized and normalized in lowered_text:
                score -= REJECT_PENALTY
        if score <= 0 or score < min_score:
            continue
        scored.append({"expert": key, "score": score})

    scored.sort(key=lambda entry: (-entry["score"], entry["expert"]))

    predictions = []
    for entry in scored[:top]:
        fit = "strong_fit" if entry["score"] >= STRONG_SCORE else "possible_fit"
        predictions.append({"expert": entry["expert"], "fit": fit, "score": entry["score"]})
    return predictions
