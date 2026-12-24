"""Specialty names in plain form and under their shared name. Pure."""

import re


def plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def specialty_group(specialty: str, groups: list[dict]) -> str:
    """The shared name of a specialty, or its own name when no group knows it."""

    name = plain(specialty)
    for group in groups:
        for word in group["words"]:
            if word in name:
                return group["group"]
    return " ".join(specialty.split())
