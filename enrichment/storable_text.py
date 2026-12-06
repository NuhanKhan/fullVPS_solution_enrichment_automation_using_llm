"""Make text and JSON PostgreSQL accepts.

A NUL character cannot be stored in text or jsonb at all, and half an emoji (a lone surrogate)
cannot be encoded as UTF-8. Both arrive from outside APIs, so every copy in this project passes
its text through here before it reaches the database.
"""


def storable_text(text: str) -> str:
    """Text PostgreSQL accepts: without \\x00, and with "?" for half an emoji (a lone surrogate)."""

    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def storable_json(value):
    """Make every key and value storable, at every depth."""

    if isinstance(value, dict):
        return {storable_text(key) if isinstance(key, str) else key: storable_json(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [storable_json(item) for item in value]
    if isinstance(value, str):
        return storable_text(value)
    return value
