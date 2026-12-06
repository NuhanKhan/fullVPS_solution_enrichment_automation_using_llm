"""Copy HubSpot's expert contacts into PostgreSQL, read only.

Two searches are made, the five expert signs and then the retainer mark (HubSpot allows at most
five OR groups in one search). Every page of both is read before anything is written. Nothing is
written unless each search is complete: its last page has no next cursor and its number of
distinct ids equals its own total. A contact found by both is kept once, from the first. Then one
transaction upserts every row and marks a row that is no longer selected as gone; nothing is ever
deleted. A record that cannot be parsed is counted and skipped, and a read with more than
HUBSPOT_MAX_UNREADABLE of them stops before it writes.
"""

import logging

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import (
    HUBSPOT_EXPERT_PROPERTIES,
    HUBSPOT_EXPERT_SIGNS,
    HUBSPOT_MAX_UNREADABLE,
    HUBSPOT_SEARCH_MAX,
)
from enrichment.hubspot_parse import (
    SEARCH_QUERIES,
    contact_id,
    expert_row,
    missing_properties,
    page,
    search_body,
)

UPSERT_SQL = (
    "INSERT INTO hubspot_experts "
    "(contact_id, first_name, last_name, email, phone, company, job_title, lifecycle_stage, "
    "contact_type, expert_specialty, expert_bio, cv, cleaned_cv, fee_schedule, litigation_history, "
    "hourly_rate, referral_fee, active_retainer, signs, properties, hs_created_at, hs_updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (contact_id) DO UPDATE SET "
    "first_name = EXCLUDED.first_name, last_name = EXCLUDED.last_name, email = EXCLUDED.email, "
    "phone = EXCLUDED.phone, company = EXCLUDED.company, job_title = EXCLUDED.job_title, "
    "lifecycle_stage = EXCLUDED.lifecycle_stage, contact_type = EXCLUDED.contact_type, "
    "expert_specialty = EXCLUDED.expert_specialty, expert_bio = EXCLUDED.expert_bio, "
    "cv = EXCLUDED.cv, cleaned_cv = EXCLUDED.cleaned_cv, fee_schedule = EXCLUDED.fee_schedule, "
    "litigation_history = EXCLUDED.litigation_history, hourly_rate = EXCLUDED.hourly_rate, "
    "referral_fee = EXCLUDED.referral_fee, active_retainer = EXCLUDED.active_retainer, "
    "signs = EXCLUDED.signs, "
    "properties = EXCLUDED.properties, hs_created_at = EXCLUDED.hs_created_at, "
    "hs_updated_at = EXCLUDED.hs_updated_at, copied_at = now(), gone_at = NULL"
)

EXISTING_IDS_SQL = "SELECT contact_id FROM hubspot_experts WHERE contact_id = ANY(%s::bigint[])"

GONE_SQL = (
    "UPDATE hubspot_experts SET gone_at = now() "
    "WHERE NOT (contact_id = ANY(%s::bigint[])) AND gone_at IS NULL"
)

REPORT_TOTALS_SQL = (
    "SELECT count(*) FILTER (WHERE gone_at IS NULL), "
    "count(*) FILTER (WHERE gone_at IS NOT NULL) FROM hubspot_experts"
)

REPORT_SIGNS_SQL = (
    "SELECT "
    "count(*) FILTER (WHERE 'expert_type' = ANY(signs)), "
    "count(*) FILTER (WHERE 'bio' = ANY(signs)), "
    "count(*) FILTER (WHERE 'cv' = ANY(signs)), "
    "count(*) FILTER (WHERE 'hourly_rate' = ANY(signs)), "
    "count(*) FILTER (WHERE 'referral_fee' = ANY(signs)), "
    "count(*) FILTER (WHERE 'retainer' = ANY(signs)) "
    "FROM hubspot_experts WHERE gone_at IS NULL"
)

REPORT_QUALITY_SQL = (
    "SELECT "
    "count(*) FILTER (WHERE contact_type IS NULL), "
    "count(*) FILTER (WHERE email IS NOT NULL), "
    "count(*) FILTER (WHERE expert_bio IS NOT NULL), "
    "count(*) FILTER (WHERE cv IS NOT NULL) "
    "FROM hubspot_experts WHERE gone_at IS NULL"
)

REPORT_LAST_SQL = "SELECT max(copied_at) FROM hubspot_experts"

REPORT_CONTACT_TYPES_SQL = (
    "SELECT coalesce(contact_type, ''), count(*) FROM hubspot_experts "
    "WHERE gone_at IS NULL GROUP BY 1 ORDER BY 1"
)

REPORT_LIFECYCLE_STAGES_SQL = (
    "SELECT coalesce(lifecycle_stage, ''), count(*) FROM hubspot_experts "
    "WHERE gone_at IS NULL GROUP BY 1 ORDER BY 1"
)


def db_error(step: str, error: Exception) -> str:
    """The database error's type only, never its text: that text repeats the row's values."""

    return f"db: {step}: {type(error).__name__}"


def execute_many(conn, sql_text: str, params: list[tuple]) -> None:
    """executemany lives on a cursor in psycopg 3, not on the connection."""

    if not params:
        return
    with conn.cursor() as cursor:
        cursor.executemany(sql_text, params)


def expert_params(row: dict) -> tuple:
    return (
        row["contact_id"],
        row["first_name"],
        row["last_name"],
        row["email"],
        row["phone"],
        row["company"],
        row["job_title"],
        row["lifecycle_stage"],
        row["contact_type"],
        row["expert_specialty"],
        row["expert_bio"],
        row["cv"],
        row["cleaned_cv"],
        row["fee_schedule"],
        row["litigation_history"],
        row["hourly_rate"],
        row["referral_fee"],
        row["active_retainer"],
        row["signs"],
        Jsonb(row["properties"]),
        row["hs_created_at"],
        row["hs_updated_at"],
    )


def save_experts(pool: ConnectionPool, rows: list[dict],
                 read_ids: list[int]) -> tuple[dict | None, str | None]:
    """Upsert every row and mark the rows outside this read as gone, in one transaction."""

    stored_ids = [row["contact_id"] for row in rows]
    try:
        with pool.connection() as conn:
            existing = set()
            if stored_ids:
                existing = {row[0] for row in
                            conn.execute(EXISTING_IDS_SQL, (stored_ids,)).fetchall()}
            execute_many(conn, UPSERT_SQL, [expert_params(row) for row in rows])
            gone = conn.execute(GONE_SQL, (read_ids,)).rowcount
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("save experts", exc)
    new = len([identifier for identifier in stored_ids if identifier not in existing])
    return {"new": new, "updated": len(stored_ids) - new, "gone": gone}, None


def read_search(client, name: str, filters: tuple) -> tuple[list | None, str | None]:
    """Every page of one search. An error unless the distinct ids read equal its own total."""

    records = []
    total = None
    after = None
    while True:
        payload, error = client.search(search_body(after, filters))
        if error:
            return None, error
        page_records, page_total, next_after, error = page(payload)
        if error:
            return None, error
        if total is None:
            total = page_total
            if total > HUBSPOT_SEARCH_MAX:
                return None, (f"hubspot: {name}: {total} matches, "
                              "more than the search can page through")
        records.extend(page_records)
        if next_after is None:
            break
        after = next_after

    distinct = {contact_id(record) for record in records} - {None}
    if len(distinct) != total:
        return None, f"hubspot: {name}: read {len(distinct)} of {total}"
    return records, None


def copy_experts(pool: ConnectionPool, client) -> tuple[dict | None, str | None]:
    """Read every expert and save the complete read. Returns (summary, error)."""

    properties, error = client.properties()
    if error:
        return None, error
    missing = missing_properties(properties, HUBSPOT_EXPERT_PROPERTIES)
    if missing:
        return None, f"hubspot: property {missing[0]} not found"

    records = []
    seen = set()
    for name, filters in SEARCH_QUERIES:
        query_records, error = read_search(client, name, filters)
        if error:
            return None, error
        for record in query_records:
            identifier = contact_id(record)
            if identifier is not None and identifier in seen:
                continue
            if identifier is not None:
                seen.add(identifier)
            records.append(record)

    read_ids = []
    rows = []
    skipped = 0
    bad_numbers = 0
    for record in records:
        identifier = contact_id(record)
        if identifier is not None:
            read_ids.append(identifier)
        row, error = expert_row(record)
        if error:
            skipped += 1
            if identifier is None:
                logging.warning(f"hubspot: a contact was skipped: {error}")
            else:
                logging.warning(f"hubspot: contact {identifier} skipped: {error}")
            continue
        rows.append(row)
        bad_numbers += row["bad_numbers"]

    if skipped > HUBSPOT_MAX_UNREADABLE:
        return None, f"hubspot: {skipped} unreadable records"

    saved, error = save_experts(pool, rows, read_ids)
    if error:
        logging.error(error)
        return None, error
    summary = {
        "read": len(records),
        "stored": len(rows),
        "new": saved["new"],
        "updated": saved["updated"],
        "gone": saved["gone"],
        "skipped": skipped,
        "bad_numbers": bad_numbers,
        "retainers": len([row for row in rows if row["active_retainer"]]),
    }
    logging.info(f"hubspot: read {summary['read']} contacts, stored {summary['stored']}, "
                 f"new {summary['new']}, updated {summary['updated']}, gone {summary['gone']}, "
                 f"skipped {summary['skipped']}, bad numbers {summary['bad_numbers']}, "
                 f"retainers {summary['retainers']}")
    return summary, None


def report(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """Counts only, over the experts that are not gone (except the gone count itself)."""

    try:
        with pool.connection() as conn:
            totals = conn.execute(REPORT_TOTALS_SQL).fetchone()
            signs = conn.execute(REPORT_SIGNS_SQL).fetchone()
            quality = conn.execute(REPORT_QUALITY_SQL).fetchone()
            last_copied_at = conn.execute(REPORT_LAST_SQL).fetchone()[0]
            contact_types = conn.execute(REPORT_CONTACT_TYPES_SQL).fetchall()
            stages = conn.execute(REPORT_LIFECYCLE_STAGES_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("report", exc)
    return {
        "experts": totals[0],
        "gone": totals[1],
        "signs": dict(zip(HUBSPOT_EXPERT_SIGNS, signs)),
        "no_contact_type": quality[0],
        "by_contact_type": {name: count for name, count in contact_types},
        "by_lifecycle_stage": {name: count for name, count in stages},
        "with_email": quality[1],
        "with_bio": quality[2],
        "with_cv": quality[3],
        "last_copied_at": last_copied_at,
    }, None
