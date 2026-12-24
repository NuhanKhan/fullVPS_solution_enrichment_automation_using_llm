"""Database side of the gatekeeper: the mailing history and a run's candidates.

The copy holds 600,000 emails, so only the addresses in the run are read and every query has a
statement timeout. A database error is returned as a step and an exception type, never as a row
value. Nothing here logs: the caller knows the run and writes counts only.
"""

import json

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import GATE_STATEMENT_TIMEOUT, RETENTION_DAYS
from enrichment.expert_contacts import prompt_keys
from enrichment.gatekeeper import (
    evaluate,
    normalize_email,
    retainer_status,
    rule_for_expert,
)

COPY_STATE_SQL = (
    "SELECT "
    "(SELECT count(*) FROM smartlead_campaigns), "
    "(SELECT count(*) FROM smartlead_leads), "
    "(SELECT count(*) FROM smartlead_emails), "
    "(SELECT max(copied_at) FROM smartlead_campaigns), "
    "(SELECT max(copied_at) FROM smartlead_leads), "
    "(SELECT max(copied_at) FROM smartlead_emails)"
)

CAMPAIGN_WORLDS_SQL = "SELECT id, client_id FROM smartlead_campaigns"

LEADS_SQL = (
    "SELECT campaign_id, lower(btrim(email)) AS email, status, category, is_unsubscribed, "
    "custom_fields FROM smartlead_leads "
    "WHERE lower(btrim(coalesce(email, ''))) = ANY(%s)"
)

EMAILS_SQL = (
    "SELECT campaign_id, lower(btrim(lead_email)) AS email, lead_category, subject, body, "
    "sent_time, is_unsubscribed, is_bounced, sender_bounce FROM smartlead_emails "
    "WHERE lower(btrim(coalesce(lead_email, ''))) = ANY(%s)"
)

RUN_SQL = "SELECT id, expert, status, cleared_at FROM runs WHERE id = %s"

JOBS_SQL = (
    "SELECT row_index, input_row, output_rows FROM jobs "
    "WHERE run_id = %s AND status = 'done' ORDER BY row_index, id"
)

RETAINERS_SQL = (
    "SELECT ec.expert, (he.active_retainer AND he.gone_at IS NULL) "
    "FROM expert_contacts ec "
    "LEFT JOIN hubspot_experts he ON he.contact_id = ec.contact_id"
)


def db_error(step: str, error: Exception) -> str:
    return f"db: {step}: {type(error).__name__}"


def guard(conn) -> None:
    """Give every query on this connection the gatekeeper's statement timeout."""

    conn.execute("SELECT set_config('statement_timeout', %s, true)", (GATE_STATEMENT_TIMEOUT,))


def load_copy(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """Counts, campaign worlds and the newest copied_at of the whole mailing history."""

    try:
        with pool.connection() as conn:
            guard(conn)
            counts = conn.execute(COPY_STATE_SQL).fetchone()
            campaigns = conn.execute(CAMPAIGN_WORLDS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read copy", exc)

    moments = [moment for moment in counts[3:6] if moment is not None]
    copies = {
        "campaigns": counts[0],
        "leads": counts[1],
        "emails": counts[2],
        "copied_at": max(moments) if moments else None,
        "worlds": {
            campaign_id: "SUB" if client_id is not None else "MAIN"
            for campaign_id, client_id in campaigns
        },
    }
    return copies, None


def world_of_campaign(worlds: dict, campaign_id) -> str:
    return worlds.get(campaign_id, "MAIN")


def load_history(pool: ConnectionPool, addresses: set[str],
                 worlds: dict) -> tuple[dict | None, str | None]:
    """The leads and emails of the named addresses only, with each row's world."""

    wanted = sorted({normalize_email(address) for address in addresses if normalize_email(address)})
    histories = {address: {"leads": [], "emails": []} for address in wanted}
    if not wanted:
        return histories, None

    try:
        with pool.connection() as conn:
            guard(conn)
            leads = conn.execute(LEADS_SQL, (wanted,)).fetchall()
            emails = conn.execute(EMAILS_SQL, (wanted,)).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read history", exc)

    for campaign_id, address, status, category, is_unsubscribed, custom_fields in leads:
        histories[address]["leads"].append({
            "world": world_of_campaign(worlds, campaign_id),
            "status": status,
            "category": category,
            "is_unsubscribed": is_unsubscribed,
            "custom_fields": custom_fields or {},
        })
    for (campaign_id, address, lead_category, subject, body, sent_time, is_unsubscribed,
         is_bounced, sender_bounce) in emails:
        histories[address]["emails"].append({
            "world": world_of_campaign(worlds, campaign_id),
            "campaign_id": campaign_id,
            "lead_category": lead_category,
            "subject": subject,
            "body": body,
            "sent_time": sent_time,
            "is_unsubscribed": is_unsubscribed,
            "is_bounced": is_bounced,
            "sender_bounce": sender_bounce,
        })
    return histories, None


def load_run(pool: ConnectionPool, run_id: int) -> tuple[dict | None, str | None]:
    """The run row, or (None, None) when there is no such run."""

    try:
        with pool.connection() as conn:
            guard(conn)
            row = conn.execute(RUN_SQL, (run_id,)).fetchone()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read run", exc)
    if row is None:
        return None, None
    return {"id": row[0], "expert": row[1], "status": row[2], "cleared_at": row[3]}, None


def load_retainers(pool: ConnectionPool) -> tuple[dict | None, str | None]:
    """{expert: True|False} for every linked expert. An expert with no link is left out."""

    try:
        with pool.connection() as conn:
            guard(conn)
            rows = conn.execute(RETAINERS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read retainers", exc)
    return {expert: bool(retainer) for expert, retainer in rows}, None


def case_name_of(output: dict) -> str:
    """The short case name the same way v_jobs finds it: unsuffixed first, then the first key."""

    direct = output.get("case_name_short")
    if direct:
        return str(direct)
    for key in sorted(output):
        if key.startswith("case_name_short_"):
            value = output.get(key)
            if value:
                return str(value)
    return ""


def load_candidates(pool: ConnectionPool, run_id: int, run_expert: str,
                    rules: dict, retainers: dict) -> tuple[list[dict] | None, int, str | None]:
    """One candidate per attorney output row. Failed and purged rows are left out and counted.

    A HubSpot expert without a prompt has no verdict of their own, so the match's fit and percentage
    stand in for it. An expert with a prompt is only ever judged by that prompt.
    """

    keys = set(prompt_keys())
    if not keys:
        return None, 0, "gate: no expert prompts found"
    try:
        with pool.connection() as conn:
            guard(conn)
            jobs = conn.execute(JOBS_SQL, (run_id,)).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, 0, db_error("read candidates", exc)

    candidates = []
    skipped = 0
    for row_index, input_row, output_rows in jobs:
        if not output_rows:
            skipped += 1
            continue
        for output in output_rows:
            if not isinstance(output, dict):
                skipped += 1
                continue
            if output.get("download_error") or output.get("extract_error"):
                skipped += 1
                continue
            expert = str(output.get("expert") or run_expert or "")
            rule = rule_for_expert(rules, expert)
            if rule.get("all_named") is True:
                fit_value = ""
            else:
                fit_value = output.get(rule.get("field"))
            candidate = {
                "run": run_id,
                "row": row_index,
                "expert": expert,
                "retainer": retainer_status(expert, retainers),
                "email": output.get("attorney_email") or "",
                "case_name": case_name_of(output),
                "fit_value": fit_value,
                "confidence": output.get("confidence_score"),
                "filed": (input_row.get("Date Filed")
                          if isinstance(input_row, dict) else None),
            }
            if output.get("expert") and expert not in keys and output.get("match_fit"):
                candidate["fit_value"] = output["match_fit"]
                candidate["confidence"] = output.get("match_percent")
                candidate["no_prompt"] = True
            candidates.append(candidate)
    return candidates, skipped, None


def database_clock(pool: ConnectionPool) -> tuple[object | None, str | None]:
    """The database's own clock, used when --at is not given."""

    try:
        with pool.connection() as conn:
            guard(conn)
            moment = conn.execute("SELECT now()").fetchone()[0]
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read clock", exc)
    return moment, None


def load_campaign_experts(path: str) -> tuple[dict | None, str | None]:
    """Read {"<campaign id>": "<prompt key>"} from the shipped JSON file."""

    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        return None, f"gate: read campaign experts {path}: {type(exc).__name__}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, f"gate: campaign experts {path} is not JSON"
    if not isinstance(data, dict):
        return None, f"gate: campaign experts {path} must be an object"
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return None, f"gate: campaign experts {path} must map campaign ids to prompt keys"
    return data, None


def check_runs(pool: ConnectionPool, run_ids: list[int], check_time,
               rules: dict, campaign_experts: dict) -> tuple[dict | None, str | None]:
    """The whole check of every run in one list, without writing anything."""

    runs = []
    for run_id in run_ids:
        run, error = load_run(pool, run_id)
        if error:
            return None, error
        if run is None:
            return None, f"gate: run {run_id} does not exist"
        if run["cleared_at"] is not None:
            return None, f"gate: run {run_id} was cleared after {RETENTION_DAYS} days"
        if run["status"] != "finished":
            return None, f"gate: run {run_id} is not finished"
        runs.append(run)

    copies, error = load_copy(pool)
    if error:
        return None, error
    if not copies["campaigns"] or not copies["leads"] or not copies["emails"]:
        return None, "gate: no mailing history copied"

    retainers, error = load_retainers(pool)
    if error:
        return None, error

    candidates = []
    skipped = 0
    for run in runs:
        run_candidates, run_skipped, error = load_candidates(
            pool, run["id"], run["expert"] or "", rules, retainers)
        if error:
            return None, error
        candidates.extend(run_candidates)
        skipped += run_skipped

    histories, error = load_history(
        pool, {candidate["email"] for candidate in candidates}, copies["worlds"])
    if error:
        return None, error

    rows = evaluate(candidates, histories, check_time, rules, campaign_experts)
    age = None
    if copies["copied_at"] is not None:
        age = (check_time - copies["copied_at"]).total_seconds() / 3600
    return {"rows": rows, "skipped_failed": skipped, "copy_age_hours": age}, None


def check_run(pool: ConnectionPool, run_id: int, check_time,
              rules: dict, campaign_experts: dict) -> tuple[dict | None, str | None]:
    """The whole check of one run, the single run form of check_runs."""

    return check_runs(pool, [run_id], check_time, rules, campaign_experts)
