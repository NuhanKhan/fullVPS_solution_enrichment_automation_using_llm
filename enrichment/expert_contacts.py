"""Which prompt key belongs to which HubSpot contact.

The link is ours, stored in expert_contacts. It is never read from or written to HubSpot. The
expert is a prompt key: the file prompts/experts/<key>.txt must exist, and the contact must be a
row of the copied hubspot_experts. One contact may belong to several prompt keys. Nothing here
logs and no contact name, email or any other field is returned: only the id, the retainer mark
and whether the contact is gone.
"""

import os

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from enrichment.config import EXPERTS_DIR

LINK_SQL = (
    "INSERT INTO expert_contacts (expert, contact_id) VALUES (%s, %s) "
    "ON CONFLICT (expert) DO UPDATE SET contact_id = EXCLUDED.contact_id, linked_at = now()"
)

CONTACT_EXISTS_SQL = "SELECT 1 FROM hubspot_experts WHERE contact_id = %s"

UNLINK_SQL = "DELETE FROM expert_contacts WHERE expert = %s"

LINKS_SQL = (
    "SELECT ec.expert, ec.contact_id, he.active_retainer, he.gone_at "
    "FROM expert_contacts ec "
    "LEFT JOIN hubspot_experts he ON he.contact_id = ec.contact_id"
)


def db_error(step: str, error: Exception) -> str:
    return f"db: {step}: {type(error).__name__}"


def prompt_keys() -> list[str]:
    """Every prompt key in the experts folder, in key order."""

    try:
        names = os.listdir(EXPERTS_DIR)
    except OSError:
        return []
    return sorted(name[:-4] for name in names if name.endswith(".txt"))


def expert_exists(expert: str) -> bool:
    return os.path.isfile(os.path.join(EXPERTS_DIR, f"{expert}.txt"))


def link_expert(pool: ConnectionPool, expert: str,
                contact_id: int) -> tuple[bool | None, str | None]:
    """Link the expert to the contact, replacing an earlier link and its linked_at."""

    if not expert_exists(expert):
        return None, f"hubspot: unknown expert {expert}"
    try:
        with pool.connection() as conn:
            if conn.execute(CONTACT_EXISTS_SQL, (contact_id,)).fetchone() is None:
                return None, f"hubspot: contact {contact_id} is not in the copy"
            conn.execute(LINK_SQL, (expert, contact_id))
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("link expert", exc)
    return True, None


def unlink_expert(pool: ConnectionPool, expert: str) -> tuple[bool | None, str | None]:
    """Remove the expert's link. An expert with no link is an error."""

    try:
        with pool.connection() as conn:
            removed = conn.execute(UNLINK_SQL, (expert,)).rowcount
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("unlink expert", exc)
    if removed == 0:
        return None, f"hubspot: {expert} is not linked"
    return True, None


def list_links(pool: ConnectionPool) -> tuple[list[dict] | None, str | None]:
    """One state per prompt key, in key order: not linked, or the contact's retainer state."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(LINKS_SQL).fetchall()
    except (psycopg.Error, PoolTimeout) as exc:
        return None, db_error("read links", exc)

    linked = {}
    for expert, contact_id, active_retainer, gone_at in rows:
        linked[expert] = (contact_id, active_retainer, gone_at)

    states = []
    for expert in prompt_keys():
        if expert not in linked:
            states.append({"expert": expert, "contact_id": None, "state": "not linked"})
            continue
        contact_id, active_retainer, gone_at = linked[expert]
        if active_retainer is None:
            state = "contact missing"
        elif gone_at is not None:
            state = "contact gone"
        elif active_retainer:
            state = "retainer yes"
        else:
            state = "retainer no"
        states.append({"expert": expert, "contact_id": contact_id, "state": state})
    return states, None
