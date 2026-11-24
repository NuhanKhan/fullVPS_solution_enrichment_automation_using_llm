import logging
import math

import requests

from enrichment.config import DECISIONS_PRICE_PER_MILLION, DECISIONS_URL
from enrichment.llm import empty_meta


def get_decisions_session() -> requests.Session:
    return requests.Session()


def number(value: object) -> float | None:
    """A finite number, or None when the field is missing or not a number."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def decisions_meta(data: dict) -> dict:
    """Who answered and how many tokens it took, with zeros when the reply does not say."""

    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    tokens_in = number(usage.get("input_tokens"))
    tokens_out = number(usage.get("output_tokens"))
    return {
        "provider": data.get("provider") or "",
        "tokens_in": int(tokens_in or 0),
        "tokens_out": int(tokens_out or 0),
        "tokens_reasoning": 0,
    }


def decisions_cost(data: dict, tokens_in: int) -> float:
    """usage.cost, or an estimate from the input tokens when the field is missing."""

    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}

    cost = number(usage.get("cost"))
    if cost is not None:
        return cost

    logging.warning("decisions: usage has no cost, estimated from the input tokens")
    return tokens_in * DECISIONS_PRICE_PER_MILLION / 1_000_000


def error_message(error: str) -> tuple[None, float, dict, str]:
    logging.error(error)
    return None, 0.0, empty_meta(), error


def ask_decisions(session: requests.Session, api_key: str, model: str, state: dict,
                  questions: dict, provider: dict, provider_names: tuple,
                  timeout: int) -> tuple[dict | None, float, dict, str | None]:
    """One decision call. Returns (answers, cost, meta, None) or (None, cost, meta, error).

    One attempt and no redirects, like every paid call. The error never holds the key, the state,
    the questions, the response body or str(exception), so a log line or a sheet cell cannot leak
    client data. A provider outside provider_names only warns, because the answer is still usable.
    Cost is always a number and is filled even when the answers cannot be used.
    """

    body = {"model": model, "state": state, "questions": questions, "provider": provider}
    headers = {"Authorization": f"Bearer {api_key}"}

    try:
        response = session.post(
            DECISIONS_URL, json=body, headers=headers, timeout=timeout, allow_redirects=False,
        )
    except requests.exceptions.ReadTimeout:
        return error_message("decisions: ReadTimeout")
    except requests.RequestException as exc:
        return error_message(f"decisions: {type(exc).__name__}")

    if response.status_code != 200:
        return error_message(f"decisions: HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError:
        return error_message("decisions: not JSON")

    if not isinstance(data, dict):
        return error_message("decisions: not JSON")

    meta = decisions_meta(data)
    cost = decisions_cost(data, meta["tokens_in"])

    if meta["provider"] not in provider_names:
        logging.warning(
            f"decisions: answered by {meta['provider'] or 'an unknown provider'}, "
            "which is not in the allowed list"
        )

    answers = data.get("answers")
    if not isinstance(answers, dict):
        return None, cost, meta, "decisions: answers is missing"

    return answers, cost, meta, None
