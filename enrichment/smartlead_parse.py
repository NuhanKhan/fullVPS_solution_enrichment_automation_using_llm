"""Pure parsers for the read-only Smartlead copy.

Every function returns a value and an error slot. An error names the column or key that is
missing, never a value: values hold names and email addresses. Blank JSON text becomes an empty
object, and JSON that cannot be read also becomes an empty object but is counted on the row, so
the copy can say how many rows were damaged without failing them.
"""

import csv
import io
import json

from enrichment.config import SMARTLEAD_CSV_FIELD_LIMIT

CAMPAIGN_KEYS = (
    "id", "name", "status", "client_id", "parent_campaign_id", "created_at", "track_settings",
)

CATEGORY_KEYS = ("id", "name", "sentiment_type")

LEAD_COLUMNS = (
    "id", "campaign_lead_map_id", "status", "category", "created_at", "first_name", "last_name",
    "email", "phone_number", "company_name", "website", "location", "custom_fields",
    "is_unsubscribed", "unsubscribed_client_id_map", "last_email_sequence_sent", "open_count",
    "reply_count",
)

EMAIL_KEYS = (
    "lead_name", "lead_email", "lead_category", "sequence_number", "stats_id", "seq_variant_id",
    "email_subject", "email_message", "sent_time", "open_time", "click_time", "reply_time",
    "is_unsubscribed", "is_bounced", "sender_bounce", "ignore_reply",
)


def _storable(text: str) -> str:
    """Text PostgreSQL accepts: without \\x00, and with "?" for half an emoji (a lone surrogate)."""

    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _text(value) -> str | None:
    """Text or None for a blank value."""

    if value is None:
        return None
    text = _storable(str(value)).strip()
    if not text:
        return None
    return text


def _int(value) -> int | None:
    """A whole number, or None when the value is blank or not a number."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _bool(value) -> bool:
    return str(value).strip().lower() == "true"


def _time(value) -> str | None:
    """The ISO time exactly as Smartlead sent it, or None."""

    return _text(value)


def _email(value) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return text.lower()


def _json_object(value) -> tuple[object, int]:
    """The parsed JSON made storable everywhere, or an empty object and one broken count."""

    if value is None or not str(value).strip():
        return {}, 0
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}, 1
    return _clean_json(parsed), 0


def _clean_json(value):
    """Make every key and value storable, at every depth."""

    if isinstance(value, dict):
        return {_storable(key) if isinstance(key, str) else key: _clean_json(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_clean_json(item) for item in value]
    if isinstance(value, str):
        return _storable(value)
    return value


def _missing(data: dict, keys: tuple, label: str) -> str | None:
    for key in keys:
        if key not in data:
            return f"parse: {label} missing key {key}"
    return None


def campaign_row(data: dict) -> tuple[dict | None, str | None]:
    """One campaign from GET /campaigns/."""

    if not isinstance(data, dict):
        return None, "parse: campaign is not an object"
    error = _missing(data, CAMPAIGN_KEYS, "campaign")
    if error:
        return None, error
    campaign_id = _int(data["id"])
    if campaign_id is None:
        return None, "parse: campaign column id is not a number"
    return {
        "id": campaign_id,
        "name": _text(data["name"]),
        "status": _text(data["status"]),
        "client_id": _int(data["client_id"]),
        "parent_campaign_id": _int(data["parent_campaign_id"]),
        "created_at": _time(data["created_at"]),
        "track_settings": _clean_json(data["track_settings"]),
    }, None


def category_row(data: dict) -> tuple[dict | None, str | None]:
    """One category from GET /leads/fetch-categories."""

    if not isinstance(data, dict):
        return None, "parse: category is not an object"
    error = _missing(data, CATEGORY_KEYS, "category")
    if error:
        return None, error
    category_id = _int(data["id"])
    if category_id is None:
        return None, "parse: category column id is not a number"
    return {
        "id": category_id,
        "name": _text(data["name"]),
        "sentiment": _text(data["sentiment_type"]),
    }, None


def lead_row(data: dict) -> tuple[dict | None, str | None]:
    """One line of the leads export, in the shape smartlead_leads stores."""

    map_id = _int(data["campaign_lead_map_id"])
    if map_id is None:
        return None, "parse: leads export column campaign_lead_map_id is blank"
    custom_fields, broken_custom_fields = _json_object(data["custom_fields"])
    unsubscribed, broken_unsubscribed = _json_object(data["unsubscribed_client_id_map"])
    return {
        "map_id": map_id,
        "lead_id": _int(data["id"]),
        "status": _text(data["status"]),
        "category": _text(data["category"]),
        "created_at": _time(data["created_at"]),
        "first_name": _text(data["first_name"]),
        "last_name": _text(data["last_name"]),
        "email": _email(data["email"]),
        "phone_number": _text(data["phone_number"]),
        "company_name": _text(data["company_name"]),
        "website": _text(data["website"]),
        "location": _text(data["location"]),
        "custom_fields": custom_fields,
        "is_unsubscribed": _bool(data["is_unsubscribed"]),
        "unsubscribed_clients": unsubscribed,
        "last_sequence": _int(data["last_email_sequence_sent"]),
        "open_count": _int(data["open_count"]),
        "reply_count": _int(data["reply_count"]),
        "json_errors": broken_custom_fields + broken_unsubscribed,
    }, None


def leads_from_csv(text: str) -> tuple[list[dict] | None, str | None]:
    """Every lead of one campaign from the CSV the leads-export path returns."""

    csv.field_size_limit(SMARTLEAD_CSV_FIELD_LIMIT)
    try:
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        columns = reader.fieldnames or []
        if not columns:
            return None, "parse: leads export has no header"
        for column in LEAD_COLUMNS:
            if column not in columns:
                return None, f"parse: leads export missing column {column}"
        rows = []
        for record in reader:
            row, error = lead_row(record)
            if error:
                return None, error
            rows.append(row)
    except csv.Error:
        return None, "parse: leads export is not readable"
    return rows, None


def email_row(data: dict) -> tuple[dict | None, str | None]:
    """One sent email from a statistics page, without its campaign id."""

    if not isinstance(data, dict):
        return None, "parse: statistics record is not an object"
    error = _missing(data, EMAIL_KEYS, "statistics record")
    if error:
        return None, error
    stats_id = _text(data["stats_id"])
    if stats_id is None:
        return None, "parse: statistics column stats_id is blank"
    return {
        "stats_id": stats_id,
        "lead_email": _email(data["lead_email"]),
        "lead_name": _text(data["lead_name"]),
        "lead_category": _text(data["lead_category"]),
        "sequence_number": _int(data["sequence_number"]),
        "variant_id": _int(data["seq_variant_id"]),
        "subject": _text(data["email_subject"]),
        "body": _long_text(data["email_message"]),
        "sent_time": _time(data["sent_time"]),
        "open_time": _time(data["open_time"]),
        "click_time": _time(data["click_time"]),
        "reply_time": _time(data["reply_time"]),
        "is_unsubscribed": _bool(data["is_unsubscribed"]),
        "is_bounced": _bool(data["is_bounced"]),
        "sender_bounce": _bool(data["sender_bounce"]),
        "ignore_reply": _bool(data["ignore_reply"]),
    }, None


def _long_text(value) -> str | None:
    """Like _text, but keeps the body's own line breaks and spacing."""

    if value is None:
        return None
    text = _storable(str(value))
    if not text.strip():
        return None
    return text


def email_page(payload: dict) -> tuple[list[dict] | None, int | None, str | None]:
    """All records of one statistics page, its total count, and an error slot."""

    if not isinstance(payload, dict):
        return None, None, "parse: statistics page is not an object"
    for key in ("total_stats", "data"):
        if key not in payload:
            return None, None, f"parse: statistics page missing key {key}"
    total = _int(payload["total_stats"])
    if total is None:
        return None, None, "parse: total_stats is not a number"
    data = payload["data"]
    if not isinstance(data, list):
        return None, None, "parse: statistics data is not a list"
    rows = []
    for record in data:
        row, error = email_row(record)
        if error:
            return None, None, error
        rows.append(row)
    return rows, total, None
