"""Email lookup rules per expert: which cases are worth paying a lookup for.

The rules file is JSON. "default" is used by an expert without an entry. An entry is either
{"all_named": true} for every named attorney without an email, or a field and the values of
that field that want a lookup.
"""

import json

DEFAULT_RULE = {"field": "expert_fit", "values": ["strong_fit", "possible_fit"]}


def rule_is_valid(rule: object) -> bool:
    if not isinstance(rule, dict):
        return False
    if set(rule) == {"all_named"}:
        return rule["all_named"] is True
    if set(rule) == {"field", "values"}:
        field = rule["field"]
        values = rule["values"]
        if not isinstance(field, str) or not field.strip():
            return False
        if not isinstance(values, list) or not values:
            return False
        for value in values:
            if not isinstance(value, str):
                return False
        return True
    return False


def load_lookup_rules(path: str) -> tuple[dict | None, str | None]:
    """Read and check the rules file. Returns (rules, None) or (None, error naming the entry)."""

    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return (None, f"lookup rules {path}: {e}")

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return (None, f"lookup rules {path}: {e}")

    if not isinstance(data, dict):
        return (None, f"lookup rules {path}: must be an object")
    if "default" not in data:
        return (None, f"lookup rules {path}: no 'default' entry")

    for name, rule in data.items():
        if not rule_is_valid(rule):
            message = (f"lookup rules {path}: entry {name!r} needs all_named true "
                       "or a field and a non-empty values list")
            return (None, message)
    return (data, None)


def rule_for_expert(rules: dict, expert: str) -> dict:
    return rules.get(expert, rules["default"])


def case_wants_lookup(rule: dict, extract: dict) -> bool:
    """True when this case is one the expert's rule pays to look up. A missing or None field is False."""

    if rule.get("all_named") is True:
        return True

    field = rule.get("field")
    if not field:
        return False
    value = extract.get(field)
    if value is None:
        return False

    wanted = []
    for allowed in rule.get("values") or []:
        wanted.append(str(allowed).strip().lower())
    return str(value).strip().lower() in wanted
