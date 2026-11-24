"""Copy Smartlead's campaigns, leads and sent emails into PostgreSQL, read only.

Every page of a campaign is saved in its own transaction with the new offset, so a crash resumes
with the next page and never reads a page twice. Nothing in smartlead_emails is ever deleted, the
leads of a campaign follow its newest export, and a campaign that reads short of its own total is
recorded in smartlead_progress.error while the copy goes on with the next one.
"""

import json
import logging

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import (
    SMARTLEAD_EMAIL_PAGE,
    SMARTLEAD_EXPORT_TIMEOUT,
    SMARTLEAD_MAX_FAILURES_IN_A_ROW,
    SMARTLEAD_PAGE_TIMEOUT,
)
from enrichment.smartlead_parse import (
    campaign_row,
    category_row,
    email_page,
    leads_from_csv,
)

CAMPAIGN_UPSERT_SQL = (
    "INSERT INTO smartlead_campaigns "
    "(id, name, status, client_id, parent_campaign_id, created_at, track_settings) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (id) DO UPDATE SET "
    "name = EXCLUDED.name, status = EXCLUDED.status, client_id = EXCLUDED.client_id, "
    "parent_campaign_id = EXCLUDED.parent_campaign_id, created_at = EXCLUDED.created_at, "
    "track_settings = EXCLUDED.track_settings, copied_at = now()"
)

CATEGORY_UPSERT_SQL = (
    "INSERT INTO smartlead_categories (id, name, sentiment) VALUES (%s, %s, %s) "
    "ON CONFLICT (id) DO UPDATE SET "
    "name = EXCLUDED.name, sentiment = EXCLUDED.sentiment, copied_at = now()"
)

LEAD_UPSERT_SQL = (
    "INSERT INTO smartlead_leads "
    "(map_id, campaign_id, lead_id, email, first_name, last_name, phone_number, company_name, "
    "website, location, status, category, is_unsubscribed, unsubscribed_clients, last_sequence, "
    "open_count, reply_count, created_at, custom_fields) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (map_id) DO UPDATE SET "
    "campaign_id = EXCLUDED.campaign_id, lead_id = EXCLUDED.lead_id, email = EXCLUDED.email, "
    "first_name = EXCLUDED.first_name, last_name = EXCLUDED.last_name, "
    "phone_number = EXCLUDED.phone_number, company_name = EXCLUDED.company_name, "
    "website = EXCLUDED.website, location = EXCLUDED.location, status = EXCLUDED.status, "
    "category = EXCLUDED.category, is_unsubscribed = EXCLUDED.is_unsubscribed, "
    "unsubscribed_clients = EXCLUDED.unsubscribed_clients, last_sequence = EXCLUDED.last_sequence, "
    "open_count = EXCLUDED.open_count, reply_count = EXCLUDED.reply_count, "
    "created_at = EXCLUDED.created_at, custom_fields = EXCLUDED.custom_fields, copied_at = now()"
)

LEAD_DELETE_SQL = "DELETE FROM smartlead_leads WHERE campaign_id = %s AND NOT (map_id = ANY(%s))"

LEAD_DELETE_ALL_SQL = "DELETE FROM smartlead_leads WHERE campaign_id = %s"

LEAD_PROGRESS_SQL = (
    "INSERT INTO smartlead_progress (campaign_id, leads_copied, leads_done_at) "
    "VALUES (%s, %s, now()) "
    "ON CONFLICT (campaign_id) DO UPDATE SET "
    "leads_copied = EXCLUDED.leads_copied, leads_done_at = now()"
)

EMAIL_INSERT_SQL = (
    "INSERT INTO smartlead_emails "
    "(stats_id, campaign_id, lead_email, lead_name, lead_category, sequence_number, variant_id, "
    "subject, body, sent_time, open_time, click_time, reply_time, is_unsubscribed, is_bounced, "
    "sender_bounce, ignore_reply) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (stats_id) DO UPDATE SET "
    "campaign_id = EXCLUDED.campaign_id, lead_email = EXCLUDED.lead_email, "
    "lead_name = EXCLUDED.lead_name, lead_category = EXCLUDED.lead_category, "
    "sequence_number = EXCLUDED.sequence_number, variant_id = EXCLUDED.variant_id, "
    "subject = EXCLUDED.subject, body = EXCLUDED.body, sent_time = EXCLUDED.sent_time, "
    "open_time = EXCLUDED.open_time, click_time = EXCLUDED.click_time, "
    "reply_time = EXCLUDED.reply_time, is_unsubscribed = EXCLUDED.is_unsubscribed, "
    "is_bounced = EXCLUDED.is_bounced, sender_bounce = EXCLUDED.sender_bounce, "
    "ignore_reply = EXCLUDED.ignore_reply, copied_at = now()"
)

COUNT_EMAILS_SQL = "SELECT count(*) FROM smartlead_emails WHERE campaign_id = %s"

EMAIL_PAGE_PROGRESS_SQL = (
    "INSERT INTO smartlead_progress "
    "(campaign_id, emails_offset, emails_total, emails_stored) VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (campaign_id) DO UPDATE SET "
    "emails_offset = EXCLUDED.emails_offset, emails_total = EXCLUDED.emails_total, "
    "emails_stored = EXCLUDED.emails_stored"
)

PROGRESS_STATE_SQL = (
    "SELECT emails_done_at, coalesce(emails_offset, 0) "
    "FROM smartlead_progress WHERE campaign_id = %s"
)

PROGRESS_ERROR_SQL = (
    "INSERT INTO smartlead_progress (campaign_id, error) VALUES (%s, %s) "
    "ON CONFLICT (campaign_id) DO UPDATE SET error = EXCLUDED.error"
)

PROGRESS_DONE_SQL = (
    "UPDATE smartlead_progress SET emails_done_at = now(), error = %s WHERE campaign_id = %s"
)

PROGRESS_SHORT_SQL = (
    "UPDATE smartlead_progress SET emails_offset = 0, emails_done_at = NULL, error = %s "
    "WHERE campaign_id = %s"
)

REPORT_CAMPAIGNS_SQL = (
    "SELECT count(*), "
    "count(*) FILTER (WHERE p.emails_done_at IS NOT NULL), "
    "count(*) FILTER (WHERE p.emails_done_at IS NULL), "
    "count(*) FILTER (WHERE coalesce(p.error, '') <> '') "
    "FROM smartlead_campaigns c LEFT JOIN smartlead_progress p ON p.campaign_id = c.id"
)

REPORT_COUNTS_SQL = (
    "SELECT "
    "(SELECT count(*) FROM smartlead_leads), "
    "(SELECT count(DISTINCT email) FROM smartlead_leads WHERE email <> ''), "
    "(SELECT count(*) FROM smartlead_emails), "
    "(SELECT count(DISTINCT lead_email) FROM smartlead_emails WHERE lead_email <> ''), "
    "(SELECT count(*) FROM ("
    "  SELECT DISTINCT e.lead_email FROM smartlead_emails e "
    "  WHERE e.lead_email <> '' AND NOT EXISTS ("
    "    SELECT 1 FROM smartlead_leads l WHERE l.email = e.lead_email"
    "  )"
    ") missing), "
    "(SELECT count(*) FROM smartlead_emails WHERE is_bounced), "
    "(SELECT count(*) FROM smartlead_emails WHERE is_bounced AND sender_bounce), "
    "(SELECT count(*) FROM smartlead_emails WHERE is_bounced AND NOT sender_bounce)"
)

REPORT_CATEGORIES_SQL = (
    "SELECT coalesce(lead_category, ''), count(*) FROM smartlead_emails GROUP BY 1 ORDER BY 1"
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


def campaign_params(row: dict) -> tuple:
    return (
        row["id"],
        row["name"],
        row["status"],
        row["client_id"],
        row["parent_campaign_id"],
        row["created_at"],
        Jsonb(row["track_settings"]),
    )


def lead_params(campaign_id: int, row: dict) -> tuple:
    return (
        row["map_id"],
        campaign_id,
        row["lead_id"],
        row["email"],
        row["first_name"],
        row["last_name"],
        row["phone_number"],
        row["company_name"],
        row["website"],
        row["location"],
        row["status"],
        row["category"],
        row["is_unsubscribed"],
        Jsonb(row["unsubscribed_clients"]),
        row["last_sequence"],
        row["open_count"],
        row["reply_count"],
        row["created_at"],
        Jsonb(row["custom_fields"]),
    )


def email_params(campaign_id: int, row: dict) -> tuple:
    return (
        row["stats_id"],
        campaign_id,
        row["lead_email"],
        row["lead_name"],
        row["lead_category"],
        row["sequence_number"],
        row["variant_id"],
        row["subject"],
        row["body"],
        row["sent_time"],
        row["open_time"],
        row["click_time"],
        row["reply_time"],
        row["is_unsubscribed"],
        row["is_bounced"],
        row["sender_bounce"],
        row["ignore_reply"],
    )


def save_leads(pool: ConnectionPool, campaign_id: int,
               rows: list[dict]) -> tuple[int | None, str | None]:
    """Replace the campaign's leads with the export, in one transaction."""

    map_ids = [row["map_id"] for row in rows]
    try:
        with pool.connection() as conn:
            execute_many(conn, LEAD_UPSERT_SQL, [lead_params(campaign_id, row) for row in rows])
            if map_ids:
                conn.execute(LEAD_DELETE_SQL, (campaign_id, map_ids))
            else:
                conn.execute(LEAD_DELETE_ALL_SQL, (campaign_id,))
            conn.execute(LEAD_PROGRESS_SQL, (campaign_id, len(rows)))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("save leads", exc)
    return len(rows), None


def insert_emails(conn, rows: list[dict]) -> None:
    """Save one page. A stats_id already stored is updated, so a re-read adds nothing twice."""

    if not rows:
        return
    params = [email_params(row["campaign_id"], row) for row in rows]
    execute_many(conn, EMAIL_INSERT_SQL, params)


def count_emails(conn, campaign_id: int) -> int:
    return conn.execute(COUNT_EMAILS_SQL, (campaign_id,)).fetchone()[0]


def save_email_page(pool: ConnectionPool, campaign_id: int, rows: list[dict],
                    next_offset: int, total: int) -> tuple[int | None, str | None]:
    """Save one page and move the offset in the same transaction."""

    try:
        with pool.connection() as conn:
            insert_emails(conn, rows)
            stored = count_emails(conn, campaign_id)
            conn.execute(EMAIL_PAGE_PROGRESS_SQL, (campaign_id, next_offset, total, stored))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("save email page", exc)
    return stored, None


def decode_json(response, label: str) -> tuple[object | None, str | None]:
    """The reply as JSON, or a parse error that never holds any of its text."""

    try:
        return json.loads(response.text), None
    except (json.JSONDecodeError, TypeError):
        return None, f"parse: {label} is not JSON"


def fetch_campaigns(client) -> tuple[list[dict] | None, int, str | None]:
    """The readable campaigns and how many records could not be read."""

    response, error = client.get("/campaigns/")
    if error:
        return None, 0, error
    payload, error = decode_json(response, "campaigns")
    if error:
        return None, 0, error
    if not isinstance(payload, list):
        return None, 0, "parse: campaigns is not a list"
    rows = []
    unreadable = 0
    for record in payload:
        row, error = campaign_row(record)
        if error:
            logging.warning(f"smartlead: one campaign was skipped: {error}")
            unreadable += 1
            continue
        rows.append(row)
    return rows, unreadable, None


def fetch_categories(client) -> tuple[list[dict] | None, str | None]:
    response, error = client.get("/leads/fetch-categories")
    if error:
        return None, error
    payload, error = decode_json(response, "categories")
    if error:
        return None, error
    if not isinstance(payload, list):
        return None, "parse: categories is not a list"
    rows = []
    for record in payload:
        row, error = category_row(record)
        if error:
            logging.warning(f"smartlead: one category was skipped: {error}")
            continue
        rows.append(row)
    return rows, None


def upsert_campaigns(pool: ConnectionPool, rows: list[dict]) -> tuple[bool | None, str | None]:
    try:
        with pool.connection() as conn:
            execute_many(conn, CAMPAIGN_UPSERT_SQL, [campaign_params(row) for row in rows])
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("save campaigns", exc)
    return True, None


def upsert_categories(pool: ConnectionPool, rows: list[dict]) -> tuple[bool | None, str | None]:
    try:
        with pool.connection() as conn:
            execute_many(conn, CATEGORY_UPSERT_SQL, [category_params(row) for row in rows])
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("save categories", exc)
    return True, None


def category_params(row: dict) -> tuple:
    return (row["id"], row["name"], row["sentiment"])


def progress_state(pool: ConnectionPool, campaign_id: int) -> tuple[bool, int, str | None]:
    """(finished, saved offset, error). A missing progress row is not finished and at offset 0."""

    try:
        with pool.connection() as conn:
            row = conn.execute(PROGRESS_STATE_SQL, (campaign_id,)).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return False, 0, db_error("read progress", exc)
    if row is None:
        return False, 0, None
    return row[0] is not None, int(row[1]), None


def record_error(pool: ConnectionPool, campaign_id: int, error: str) -> None:
    try:
        with pool.connection() as conn:
            conn.execute(PROGRESS_ERROR_SQL, (campaign_id, error))
    except (psycopg.Error, PoolTimeout):
        logging.warning(f"smartlead: campaign {campaign_id} failed and its error could not be saved")


def finish_campaign(pool: ConnectionPool, campaign_id: int,
                    error: str | None) -> tuple[bool | None, str | None]:
    try:
        with pool.connection() as conn:
            conn.execute(PROGRESS_DONE_SQL, (error, campaign_id))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("finish campaign", exc)
    return True, None


def finish_short(pool: ConnectionPool, campaign_id: int,
                 error: str) -> tuple[bool | None, str | None]:
    """Leave the campaign unfinished at offset 0 so the next run reads it again."""

    try:
        with pool.connection() as conn:
            conn.execute(PROGRESS_SHORT_SQL, (error, campaign_id))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("record short campaign", exc)
    return True, None


def read_email_pages(pool: ConnectionPool, client, campaign_id: int,
                     start_offset: int) -> tuple[int | None, int | None, int, str | None]:
    """Read pages until one is short or empty. Returns (stored, total, read, error)."""

    offset = start_offset
    stored = 0
    total = 0
    read = 0
    while True:
        response, error = client.get(
            f"/campaigns/{campaign_id}/statistics",
            params={"limit": SMARTLEAD_EMAIL_PAGE, "offset": offset},
            timeout=SMARTLEAD_PAGE_TIMEOUT,
        )
        if error:
            return None, None, read, error
        payload, error = decode_json(response, "statistics")
        if error:
            return None, None, read, error
        rows, total, error = email_page(payload)
        if error:
            return None, None, read, error
        for row in rows:
            row["campaign_id"] = campaign_id
        next_offset = offset + len(rows)
        stored, error = save_email_page(pool, campaign_id, rows, next_offset, total)
        if error:
            return None, None, read, error
        read += len(rows)
        if len(rows) < SMARTLEAD_EMAIL_PAGE:
            return stored, total, read, None
        offset = next_offset


def copy_campaign(pool: ConnectionPool, client, campaign_id: int,
                  refresh: bool) -> tuple[dict | None, str | None]:
    """Copy one campaign's leads, then all its emails, resuming at the saved offset."""

    response, error = client.get(f"/campaigns/{campaign_id}/leads-export",
                                 timeout=SMARTLEAD_EXPORT_TIMEOUT)
    if error:
        return None, error
    leads, error = leads_from_csv(response.text)
    if error:
        return None, error
    lead_count, error = save_leads(pool, campaign_id, leads)
    if error:
        return None, error
    broken = sum(row["json_errors"] for row in leads)
    if broken:
        logging.warning(f"smartlead: campaign {campaign_id}: {broken} leads had unreadable JSON")

    _, offset, error = progress_state(pool, campaign_id)
    if error:
        return None, error
    start_offset = 0 if refresh else offset

    stored, total, read, error = read_email_pages(pool, client, campaign_id, start_offset)
    if error:
        return None, error
    if stored < total:
        logging.info(f"smartlead: campaign {campaign_id} read {stored} of {total}, reading it once more")
        stored, total, again, error = read_email_pages(pool, client, campaign_id, 0)
        if error:
            return None, error
        read += again

    error_text = None
    if stored < total:
        error_text = f"stored {stored} of {total}"
        logging.warning(f"smartlead: campaign {campaign_id} {error_text}")
        _, error = finish_short(pool, campaign_id, error_text)
    else:
        _, error = finish_campaign(pool, campaign_id, None)
    if error:
        return None, error
    return {"leads": lead_count, "emails": read, "stored": stored, "total": total}, None


def copy_all(pool: ConnectionPool, client, campaign_ids: list[int] | None = None,
             refresh: bool = False) -> tuple[dict | None, str | None]:
    """Copy every campaign, or only the named ones. Returns (summary, error)."""

    campaigns, unreadable, error = fetch_campaigns(client)
    if error:
        return None, error

    if campaign_ids is not None:
        known = {campaign["id"] for campaign in campaigns}
        for campaign_id in campaign_ids:
            if campaign_id not in known:
                return None, f"smartlead: campaign {campaign_id} not found"

    _, error = upsert_campaigns(pool, campaigns)
    if error:
        return None, error

    categories, error = fetch_categories(client)
    if error:
        logging.warning("smartlead: categories were not copied")
    else:
        _, error = upsert_categories(pool, categories)
        if error:
            logging.warning("smartlead: categories were not copied")

    wanted = None if campaign_ids is None else set(campaign_ids)
    summary = {"campaigns": 0, "skipped": 0, "leads": 0, "emails": 0, "failed": unreadable}
    failures_in_a_row = 0
    for campaign in campaigns:
        campaign_id = campaign["id"]
        if wanted is not None and campaign_id not in wanted:
            continue
        finished, _, error = progress_state(pool, campaign_id)
        if error:
            record_error(pool, campaign_id, error)
            summary["failed"] += 1
            failures_in_a_row += 1
            if failures_in_a_row >= SMARTLEAD_MAX_FAILURES_IN_A_ROW:
                return summary, "copy: three campaigns in a row failed"
            continue
        if finished and not refresh:
            summary["skipped"] += 1
            logging.info(f"smartlead: campaign {campaign_id} already copied, skipped")
            continue

        result, error = copy_campaign(pool, client, campaign_id, refresh)
        if error:
            record_error(pool, campaign_id, error)
            summary["failed"] += 1
            failures_in_a_row += 1
            logging.warning(f"smartlead: campaign {campaign_id} failed: {error}")
            if failures_in_a_row >= SMARTLEAD_MAX_FAILURES_IN_A_ROW:
                return summary, "copy: three campaigns in a row failed"
            continue

        failures_in_a_row = 0
        summary["campaigns"] += 1
        summary["leads"] += result["leads"]
        summary["emails"] += result["emails"]
        logging.info(f"smartlead: campaign {campaign_id}: {result['leads']} leads, "
                     f"{result['emails']} emails")
    return summary, None


def report(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """Counts only, for the report command."""

    try:
        with pool.connection() as conn:
            campaigns = conn.execute(REPORT_CAMPAIGNS_SQL).fetchone()
            counts = conn.execute(REPORT_COUNTS_SQL).fetchone()
            categories = conn.execute(REPORT_CATEGORIES_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("report", exc)
    return {
        "campaigns": campaigns[0],
        "campaigns_done": campaigns[1],
        "campaigns_not_done": campaigns[2],
        "campaigns_with_error": campaigns[3],
        "leads": counts[0],
        "distinct_lead_emails": counts[1],
        "sent_emails": counts[2],
        "distinct_people_emailed": counts[3],
        "people_no_longer_in_leads": counts[4],
        "bounced": counts[5],
        "bounced_sender": counts[6],
        "bounced_other": counts[7],
        "emails_per_category": {category: count for category, count in categories},
    }, None
