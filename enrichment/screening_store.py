"""Screening results in PostgreSQL: one row per category and radar link, and the experts to name for them."""

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.screening_experts import expert_name, searchable_title
from enrichment.storable_text import storable_json

SAVE_SQL = """
INSERT INTO screenings (category, radar_link, version, status, kind, input_row, result, flags, raw_reply,
                        error, cost, provider, tokens_in, tokens_out, tokens_reasoning, seconds)
VALUES (%(category)s, %(radar_link)s, %(version)s, %(status)s, %(kind)s, %(row)s, %(result)s, %(flags)s,
        %(raw_reply)s, %(error)s, %(cost)s, %(provider)s, %(tokens_in)s, %(tokens_out)s,
        %(tokens_reasoning)s, %(seconds)s)
ON CONFLICT (category, radar_link) DO UPDATE SET
    version = EXCLUDED.version, status = EXCLUDED.status, kind = EXCLUDED.kind,
    input_row = EXCLUDED.input_row, result = EXCLUDED.result, flags = EXCLUDED.flags,
    raw_reply = EXCLUDED.raw_reply, error = EXCLUDED.error, cost = EXCLUDED.cost,
    provider = EXCLUDED.provider, tokens_in = EXCLUDED.tokens_in, tokens_out = EXCLUDED.tokens_out,
    tokens_reasoning = EXCLUDED.tokens_reasoning, seconds = EXCLUDED.seconds, created_at = now()
"""
LOAD_SQL = (
    "SELECT category, radar_link, version, status, kind, input_row, result, flags, raw_reply, error "
    "FROM screenings WHERE category = %s ORDER BY (input_row->>'row_index')::int, radar_link"
)
LINKS_SQL = "SELECT radar_link FROM screenings WHERE category = %s AND version = %s"
OK_LINKS_SQL = LINKS_SQL + " AND status = 'ok'"
# The client's rule (2026-12-24): any expert with a referral fee may be used. Active retainers are
# taken too, because several of them have no fee entered.
USABLE_EXPERTS_SQL = (
    "SELECT h.first_name, h.last_name, h.email, h.job_title, h.expert_specialty, h.active_retainer, h.expert_bio, "
    "(SELECT coalesce(array_agg(e.expert ORDER BY e.expert), '{}') FROM expert_contacts e "
    " WHERE e.contact_id = h.contact_id) "
    "FROM hubspot_experts h "
    "WHERE h.gone_at IS NULL AND (h.referral_fee > 0 OR h.active_retainer) ORDER BY h.contact_id"
)


def save_screening(pool: ConnectionPool, entry: dict) -> tuple[bool | None, str | None]:
    """Store or update one result. The error names the kind of failure only, never the case."""

    entry = storable_json(entry)
    values = dict(entry)
    values["row"] = Jsonb(entry["row"])
    values["flags"] = Jsonb(entry["flags"])
    values["result"] = None if entry["result"] is None else Jsonb(entry["result"])
    try:
        with pool.connection() as conn:
            conn.execute(SAVE_SQL, values)
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: save screening: {type(exc).__name__}"
    return True, None


def load_screenings(pool: ConnectionPool, category: str) -> tuple[list[dict] | None, str | None]:
    """Every result of a category, in sheet order."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LOAD_SQL, (category,)).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load screenings: {type(exc).__name__}"
    keys = ("category", "radar_link", "version", "status", "kind", "row", "result", "flags", "raw_reply", "error")
    return [dict(zip(keys, row, strict=True)) for row in rows], None


def load_screened_links(pool: ConnectionPool, category: str, version: str,
                        held: bool = True) -> tuple[set | None, str | None]:
    """The links this version has already answered. Held answers count unless held is False: they
    were paid for, and are asked again only on purpose."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LINKS_SQL if held else OK_LINKS_SQL, (category, version)).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load screened links: {type(exc).__name__}"
    return {row[0] for row in rows}, None


def load_usable_experts(pool: ConnectionPool) -> tuple[list[dict] | None, str | None]:
    """The HubSpot experts we may name: name, title (all the text to search), retainer,
    about (the bio) and prompts (the linked prompt keys)."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(USABLE_EXPERTS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, f"db: load experts: {type(exc).__name__}"
    experts = []
    for first, last, email, job_title, specialty, retainer, bio, prompt_keys in rows:
        experts.append({
            "name": expert_name(first, last, email),
            "title": searchable_title(job_title, specialty, prompt_keys),
            "retainer": retainer,
            "about": bio or "",
            "prompts": prompt_keys,
        })
    return experts, None
