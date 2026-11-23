import json
import logging

from openai import APIError, OpenAI

from enrichment.config import (
    LLM_MAX_RETRIES,
    LLM_TIMEOUT,
    OPENROUTER_API_KEY,
    OPENROUTER_BASE_URL,
)


def get_openrouter_client() -> OpenAI:
    return OpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url=OPENROUTER_BASE_URL,
        timeout=LLM_TIMEOUT,
        max_retries=LLM_MAX_RETRIES,
    )


def reply_cost(usage: object) -> float:
    """Dollar cost OpenRouter reports in usage.cost, 0.0 when it is missing."""

    cost = getattr(usage, "cost", None)
    if cost is None:
        return 0.0
    return float(cost)


def empty_meta() -> dict:
    """Who answered and how many tokens it took, when there is no reply to read it from."""

    return {"provider": "", "tokens_in": 0, "tokens_out": 0, "tokens_reasoning": 0}


def reply_meta(response: object) -> dict:
    """Who answered and how many tokens it took, with zeros when the reply does not say."""

    usage = getattr(response, "usage", None)
    details = getattr(usage, "completion_tokens_details", None)
    return {
        "provider": getattr(response, "provider", None) or "",
        "tokens_in": int(getattr(usage, "prompt_tokens", 0) or 0),
        "tokens_out": int(getattr(usage, "completion_tokens", 0) or 0),
        "tokens_reasoning": int(getattr(details, "reasoning_tokens", 0) or 0),
    }


def chat(client: OpenAI, model: str, messages: list[dict], json_mode: bool,
         provider: dict, provider_names: tuple, max_tokens: int | None = None) -> tuple[str | None, float, dict, str | None]:
    """One chat completion. Returns (reply text, cost, meta, None) or (None, cost, meta, error).

    provider is the OpenRouter routing rule and provider_names the display names it may answer
    with. A reply from any other provider is an error, and its cost is kept. Cost is always a
    number; a failed request counts as 0.0, since OpenRouter returns no usage for it.
    max_tokens is sent only when given, so a caller that does not care keeps the provider's own limit.
    A reply cut off at the limit is an error even when some text came back: a cut JSON is worthless.
    """

    kwargs = {"model": model, "messages": messages, "extra_body": {"provider": provider}}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens

    try:
        response = client.chat.completions.create(**kwargs)
    except APIError as e:
        logging.error(f"Error calling {model}: {e}")
        return (None, 0.0, empty_meta(), str(e))

    meta = reply_meta(response)
    cost = reply_cost(response.usage)

    # OpenRouter can answer 200 with no choices and no provider when the upstream provider fails
    if not response.choices and not meta["provider"]:
        return (None, cost, meta, f"{model} returned no choices")

    if meta["provider"] not in provider_names:
        error = f"answered by {meta['provider'] or 'an unknown provider'}, which is not allowed"
        logging.error(f"Error calling {model}: {error}")
        return (None, cost, meta, error)

    if not response.choices:
        return (None, cost, meta, f"{model} returned no choices")

    choice = response.choices[0]
    finish_reason = getattr(choice, "finish_reason", None) or "unknown"

    if finish_reason == "length":
        if max_tokens is None:
            return (None, cost, meta, f"{model} stopped at its output limit")
        return (None, cost, meta, f"{model} stopped at the limit of {max_tokens} tokens")

    content = choice.message.content
    if not content:
        return (None, cost, meta, f"{model} returned an empty reply (finish reason: {finish_reason})")

    return (content, cost, meta, None)


def parse_json_response(content: str) -> tuple[dict | None, str | None]:
    """Pull the JSON object out of an LLM reply, ignoring code fences and text around it."""

    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        text = text.removeprefix("json")
        text = text.strip()

    if text.startswith("["):
        return (None, "expected a JSON object, got a list")

    start = text.find("{")
    if start == -1:
        return (None, "no JSON object in reply")

    # json has no non-raising parser, so this is the one try/except allowed in pure code
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as e:
        return (None, f"invalid JSON: {e}")

    return (data, None)
