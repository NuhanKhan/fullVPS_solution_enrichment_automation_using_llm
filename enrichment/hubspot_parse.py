"""Pure parsers for the read-only HubSpot experts copy.

Every function returns a value and an error slot. An error names the key or column that is wrong,
never a value: a value can hold a name, an email address or a fee. Text is made storable in one
place, `storable_text`, so a NUL or a half emoji never reaches PostgreSQL.
"""

from decimal import Decimal, InvalidOperation

from enrichment.config import (
    HUBSPOT_EXPERT_PROPERTIES,
    HUBSPOT_SEARCH_LIMIT,
)
from enrichment.storable_text import storable_json, storable_text

CORPORATE_CONTACT_TYPE = "corporate"

SEARCH_FILTERS = (
    {"propertyName": "attorney_type", "operator": "EQ", "value": CORPORATE_CONTACT_TYPE},
    {"propertyName": "expert_bio", "operator": "HAS_PROPERTY"},
    {"propertyName": "cv", "operator": "HAS_PROPERTY"},
    {"propertyName": "hourly_rate", "operator": "HAS_PROPERTY"},
    {"propertyName": "referral_fee", "operator": "HAS_PROPERTY"},
)

# HubSpot allows at most five OR groups in one search, so the retainer mark is a second search.
RETAINER_FILTERS = (
    {"propertyName": "active_retainer", "operator": "EQ", "value": "true"},
)

# Read in this order; a contact found by both is kept from the first.
SEARCH_QUERIES = (
    ("experts", SEARCH_FILTERS),
    ("retainers", RETAINER_FILTERS),
)


def search_body(after: str | None = None, filters: tuple = SEARCH_FILTERS) -> dict:
    """The body of one contacts search: one OR group per filter, sorted by id, 200 a page."""

    body = {
        "filterGroups": [{"filters": [dict(item)]} for item in filters],
        "properties": list(HUBSPOT_EXPERT_PROPERTIES),
        "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}],
        "limit": HUBSPOT_SEARCH_LIMIT,
    }
    if after is not None:
        body["after"] = after
    return body


def _text(value) -> str | None:
    """Text or None for a blank value."""

    if value is None:
        return None
    text = storable_text(str(value)).strip()
    if not text:
        return None
    return text


def _email(value) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return text.lower()


def _has_value(value) -> bool:
    """A value of only spaces is no value."""

    return _text(value) is not None


def _number(value) -> tuple[Decimal | None, int]:
    """A number from HubSpot's text, or None and one bad number."""

    if value is None:
        return None, 0
    text = storable_text(str(value)).strip()
    if not text:
        return None, 0
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, 1
    if not number.is_finite():
        return None, 1
    return number, 0


def _is_true(value) -> bool:
    """HubSpot's checkbox: the text "true" in any case, or a JSON true. Anything else is not."""

    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return False
    return value.strip().lower() == "true"


def _int(value) -> int | None:
    """A whole number, or None when the value is blank or not a number."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not (text.isascii() and text.isdigit()):
        return None
    return int(text)


def contact_id(record) -> int | None:
    """HubSpot's contact id, or None when the record has no usable id."""

    if not isinstance(record, dict):
        return None
    return _int(record.get("id"))


def missing_properties(results, wanted) -> list[str]:
    """Names in `wanted` that the account's property list does not hold, in `wanted` order."""

    names = set()
    if isinstance(results, list):
        for item in results:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.add(item["name"])
    return [name for name in wanted if name not in names]


def expert_signs(properties) -> list[str]:
    """Which of the six signs the contact has, in the fixed order."""

    if not isinstance(properties, dict):
        return []
    signs = []
    attorney_type = properties.get("attorney_type")
    if isinstance(attorney_type, str) and attorney_type.strip() == CORPORATE_CONTACT_TYPE:
        signs.append("expert_type")
    if _has_value(properties.get("expert_bio")):
        signs.append("bio")
    if _has_value(properties.get("cv")):
        signs.append("cv")
    if _has_value(properties.get("hourly_rate")):
        signs.append("hourly_rate")
    if _has_value(properties.get("referral_fee")):
        signs.append("referral_fee")
    if _is_true(properties.get("active_retainer")):
        signs.append("retainer")
    return signs


def expert_row(record) -> tuple[dict | None, str | None]:
    """One HubSpot contact in the shape hubspot_experts stores."""

    if not isinstance(record, dict):
        return None, "parse: contact is not an object"
    identifier = contact_id(record)
    if identifier is None:
        return None, "parse: contact has no id"
    properties = record.get("properties")
    if not isinstance(properties, dict):
        return None, "parse: contact has no properties"

    hourly_rate, hourly_bad = _number(properties.get("hourly_rate"))
    referral_fee, fee_bad = _number(properties.get("referral_fee"))
    return {
        "contact_id": identifier,
        "first_name": _text(properties.get("firstname")),
        "last_name": _text(properties.get("lastname")),
        "email": _email(properties.get("email")),
        "phone": _text(properties.get("phone")),
        "company": _text(properties.get("company")),
        "job_title": _text(properties.get("jobtitle")),
        "lifecycle_stage": _text(properties.get("lifecyclestage")),
        "contact_type": _text(properties.get("attorney_type")),
        "expert_specialty": _text(properties.get("expert_specialty")),
        "expert_bio": _text(properties.get("expert_bio")),
        "cv": _text(properties.get("cv")),
        "cleaned_cv": _text(properties.get("cleaned_cv")),
        "fee_schedule": _text(properties.get("fee_schedule")),
        "litigation_history": _text(properties.get("litigation_history")),
        "hourly_rate": hourly_rate,
        "referral_fee": referral_fee,
        "active_retainer": _is_true(properties.get("active_retainer")),
        "signs": expert_signs(properties),
        "properties": storable_json(properties),
        "hs_created_at": _text(record.get("createdAt")),
        "hs_updated_at": _text(record.get("updatedAt")),
        "bad_numbers": hourly_bad + fee_bad,
    }, None


def page(payload) -> tuple[list[dict] | None, int | None, str | None, str | None]:
    """The raw records of one search page, its total, the next cursor and an error slot."""

    if not isinstance(payload, dict):
        return None, None, None, "parse: search page is not an object"
    results = payload.get("results")
    if not isinstance(results, list):
        return None, None, None, "parse: search results is not a list"
    total = _int(payload.get("total"))
    if total is None:
        return None, None, None, "parse: total is not a number"
    next_after = None
    paging = payload.get("paging")
    if isinstance(paging, dict):
        next_page = paging.get("next")
        if (isinstance(next_page, dict)
                and isinstance(next_page.get("after"), str)
                and next_page["after"]):
            next_after = next_page["after"]
    return results, total, next_after, None
