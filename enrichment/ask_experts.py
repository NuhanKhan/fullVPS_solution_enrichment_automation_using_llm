from enrichment.config import MATCH_FULL_PROMPTS


def experts_to_ask(predictions: list[dict], top: int = MATCH_FULL_PROMPTS) -> list[str]:
    """The experts who get the full prompt: the first top ranked, then every apart expert.

    An apart expert takes no rank place, so it is added after the ranked ones. An expert already
    in the first top is not repeated. A shorter list is returned as it is.
    """

    chosen = []
    for entry in predictions:
        if entry.get("apart") is True:
            continue
        if len(chosen) < top:
            chosen.append(entry["expert"])

    for entry in predictions:
        if entry.get("apart") is not True:
            continue
        if entry["expert"] in chosen:
            continue
        chosen.append(entry["expert"])

    return chosen
