from enrichment.config import MATCH_FULL_PROMPTS, MATCH_SURE_CONFIDENCE


def experts_to_ask(predictions: list[dict], top: int = MATCH_FULL_PROMPTS,
                   sure: int = MATCH_SURE_CONFIDENCE, home: str | None = None) -> list[str]:
    """The experts who get the full prompt: the first top ranked, then every later ranked expert
    whose confidence is at least sure, then every apart expert, then the home expert.

    An apart expert takes no rank place, so it is added after the ranked ones. The home expert is
    the one whose file the complaint came from: it is always asked, last unless it was chosen
    already. An expert already chosen is not repeated. A shorter list is returned as it is.
    """

    chosen = []
    ranked = 0
    for entry in predictions:
        if entry.get("apart") is True:
            continue
        ranked += 1
        if ranked <= top or entry["confidence"] >= sure:
            chosen.append(entry["expert"])

    for entry in predictions:
        if entry.get("apart") is not True:
            continue
        if entry["expert"] in chosen:
            continue
        chosen.append(entry["expert"])

    if home and home not in chosen:
        chosen.append(home)

    return chosen
