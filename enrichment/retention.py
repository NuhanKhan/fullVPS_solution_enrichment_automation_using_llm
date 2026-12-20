import os
import re
from datetime import datetime

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from enrichment.config import (
    COMPLAINT_LINK_COLUMN,
    OUTPUT_DIR,
    RETENTION_BATCH_ROWS,
    RETENTION_DAYS,
)
from enrichment.run_lock import RUN_LOCK_CLASS_ID

# A lock of its own, apart from the run locks: two purges must not fight, and a purge must never
# look like a resume to v_run_live. The second argument is 0 because the lock is database-wide.
PURGE_LOCK_CLASS_ID = 482014
PURGE_LOCK_OBJECT_ID = 0

PURGE_LOCK_SQL = "SELECT pg_try_advisory_lock(%s, %s)"
TRY_RUN_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(%s, %s)"
RUN_CLEARED_SQL = "SELECT cleared_at IS NOT NULL FROM runs WHERE id = %s"
CUTOFF_SQL = "SELECT now() - make_interval(days => %s)"
OLD_RUNS_SQL = (
    "SELECT r.id FROM runs r WHERE r.created_at < %s "
    "AND (r.cleared_at IS NULL OR EXISTS ("
    "SELECT 1 FROM jobs j WHERE j.run_id = r.id AND j.cleared IS NULL)) "
    "ORDER BY r.id"
)
MARK_RUN_CLEARED_SQL = (
    "UPDATE runs SET cleared_at = now() WHERE id = %s AND cleared_at IS NULL RETURNING id"
)
COUNT_RUN_JOBS_SQL = "SELECT count(*) FROM jobs WHERE run_id = %s AND cleared IS NULL"
SELECT_JOB_CONTENT_SQL = (
    "SELECT id, output_rows, input_row, error FROM jobs "
    "WHERE run_id = %s AND cleared IS NULL "
    "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED"
)
UPDATE_JOB_CONTENT_SQL = (
    "UPDATE jobs SET output_rows = NULL, input_row = %s, error = %s, cleared = %s WHERE id = %s"
)

COUNT_OLD_SQL = sql.SQL("SELECT count(*) FROM {table} WHERE created_at < %s")
DELETE_OLD_SQL = sql.SQL(
    "DELETE FROM {table} WHERE ctid IN ("
    "SELECT ctid FROM {table} WHERE created_at < %s "
    "ORDER BY ctid LIMIT %s FOR UPDATE SKIP LOCKED)"
)

RUN_FOR_CSV_SQL = "SELECT created_at < %s, cleared_at IS NOT NULL FROM runs WHERE id = %s"

# The saved answers, one row per complaint or per complaint and version. Nothing here is a count
# or a cost: the costs live in job_steps and tool_costs, which are never purged.
SAVED_ANSWER_TABLES = (
    "extracts",
    "ocr_texts",
    "readings",
    "reading_lookups",
    "matches",
    "match_checks",
    "screenings",
)

CSV_RUN_NAME = re.compile(r"^run_(\d+)\.csv$")

# Only these step names may survive in a retained error column. Anything else becomes "error",
# so a message that carries an email address, a URL or a person's name loses it.
SAFE_ERROR_LABELS = frozenset({
    "board",
    "cache",
    "check",
    "claims",
    "db",
    "decisions",
    "download",
    "email_lookup",
    "export",
    "extract",
    "files",
    "llm",
    "match",
    "native",
    "ocr",
    "parse",
    "prompt",
    "read",
    "resume",
    "retry",
    "scan",
    "sheets",
    "smartlead",
    "strip",
    "validate",
    "worker",
})

COUNT_LABELS = (
    ("runs", "runs"),
    ("live_runs", "live runs"),
    ("jobs", "jobs"),
    ("extracts", "extracts"),
    ("ocr_texts", "OCR texts"),
    ("readings", "readings"),
    ("reading_lookups", "reading lookups"),
    ("matches", "matches"),
    ("match_checks", "match checks"),
    ("screenings", "screenings"),
    ("csv_files", "CSV files"),
)


def db_message(exc: psycopg.Error) -> str:
    """The error class and PostgreSQL's state, never a row's text or any dynamic message."""

    if exc.sqlstate:
        return f"{type(exc).__name__} [{exc.sqlstate}]"
    return type(exc).__name__


def safe_error_label(error: str | None) -> str | None:
    """A known step name only, or "error". No dynamic detail of a row is kept."""

    if not error:
        return None
    head = " ".join(str(error).split()).split(":", 1)[0].strip().lower()
    if head in SAFE_ERROR_LABELS:
        return head
    return "error"


def zero_counts() -> dict:
    counts = {}
    for key, _label in COUNT_LABELS:
        counts[key] = 0
    return counts


def counts_text(counts: dict) -> str:
    """The dry run and the real purge print the same numbers, in the same order."""

    if counts.get("skipped"):
        return "another purge is running, nothing done"
    parts = []
    for key, label in COUNT_LABELS:
        parts.append(f"{counts.get(key, 0)} {label}")
    return ", ".join(parts)


def acquire_purge_lock(database_url: str) -> tuple[psycopg.Connection | None, str | None]:
    """Take the one purge lock on a connection of its own. None when another purge holds it."""

    try:
        connection = psycopg.connect(database_url, autocommit=True)
    except psycopg.Error as exc:
        return (None, f"db: acquire purge lock: {db_message(exc)}")

    try:
        taken = connection.execute(
            PURGE_LOCK_SQL, (PURGE_LOCK_CLASS_ID, PURGE_LOCK_OBJECT_ID)
        ).fetchone()[0]
    except psycopg.Error as exc:
        connection.close()
        return (None, f"db: acquire purge lock: {db_message(exc)}")

    if not taken:
        connection.close()
        return (None, None)
    return (connection, None)


def release_purge_lock(connection: psycopg.Connection) -> None:
    connection.close()


def purge_cutoff(pool: ConnectionPool, days: int = RETENTION_DAYS) -> tuple[datetime | None, str | None]:
    """The database clock's cut-off: a row created exactly at it is kept, one before it is deleted."""

    try:
        with pool.connection() as conn:
            row = conn.execute(CUTOFF_SQL, (days,)).fetchone()
    except psycopg.Error as exc:
        return (None, f"db: purge cut-off: {db_message(exc)}")
    return (row[0], None)


def old_run_ids(pool: ConnectionPool, cutoff: datetime) -> tuple[list[int] | None, str | None]:
    try:
        with pool.connection() as conn:
            rows = conn.execute(OLD_RUNS_SQL, (cutoff,)).fetchall()
    except psycopg.Error as exc:
        return (None, f"db: select old runs: {db_message(exc)}")
    ids = []
    for row in rows:
        ids.append(row[0])
    return ids, None


def reduced_input_row(input_row: dict | None) -> dict:
    """What a job's input row keeps: the row number and the complaint link, nothing else."""

    if not input_row:
        return {}
    reduced = {}
    for key in ("row_index", COMPLAINT_LINK_COLUMN):
        if key in input_row:
            reduced[key] = input_row[key]
    return reduced


def first_output_error(output_rows: list[dict] | None) -> str | None:
    if not output_rows:
        return None
    first = output_rows[0]
    if not isinstance(first, dict):
        return None
    return first.get("download_error") or first.get("extract_error")


def cleared_metadata(output_rows: list[dict] | None) -> list[dict]:
    """One entry per output row: the expert and the kind of its error, and nothing else.

    v_job_experts reads this after output_rows is gone, so the screens keep the same attorney
    counts and the same failed rows.
    """

    cleared = []
    if not output_rows:
        return cleared
    for output_row in output_rows:
        entry = {"expert": "", "error": ""}
        if isinstance(output_row, dict):
            entry["expert"] = output_row.get("expert") or ""
            failure = output_row.get("download_error") or output_row.get("extract_error")
            if failure:
                entry["error"] = safe_error_label(failure)
        cleared.append(entry)
    return cleared


def stored_error(output_rows: list[dict] | None, error: str | None) -> str | None:
    """The job's error as a safe step label, also when an old row kept it in its output."""

    failure = error or first_output_error(output_rows)
    return safe_error_label(failure)


def clear_run_job_batch(pool: ConnectionPool, run_id: int,
                        batch_rows: int = RETENTION_BATCH_ROWS) -> tuple[int | None, str | None]:
    """Clear at most one batch of a run's jobs in one transaction. Returns (rows cleared, error)."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(SELECT_JOB_CONTENT_SQL, (run_id, batch_rows)).fetchall()
            for job_id, output_rows, input_row, error in rows:
                conn.execute(UPDATE_JOB_CONTENT_SQL, (
                    Jsonb(reduced_input_row(input_row)),
                    stored_error(output_rows, error),
                    Jsonb(cleared_metadata(output_rows)),
                    job_id,
                ))
    except psycopg.Error as exc:
        return (None, f"db: clear job content: {db_message(exc)}")
    return (len(rows), None)


def clear_run_jobs(pool: ConnectionPool, run_id: int,
                   batch_rows: int = RETENTION_BATCH_ROWS) -> tuple[int, str | None]:
    """Clear every job of a run in small transactions, safe to stop and start again."""

    total = 0
    while True:
        cleared, error = clear_run_job_batch(pool, run_id, batch_rows)
        if error:
            return (total, error)
        total += cleared
        if cleared < batch_rows:
            return (total, None)


def mark_run_cleared(pool: ConnectionPool, run_id: int) -> tuple[str | None, str | None]:
    """Take the run lock and set cleared_at in one transaction.

    Returns ("marked", None) for a run cleared now, ("already", None) for one cleared before, and
    ("live", None) when a resume holds the run lock: a live run is never cleared. A resume that
    starts after this commit reads cleared_at and refuses, so the two cannot overlap.
    """

    try:
        with pool.connection() as conn:
            taken = conn.execute(TRY_RUN_LOCK_SQL, (RUN_LOCK_CLASS_ID, run_id)).fetchone()[0]
            if not taken:
                return ("live", None)
            marked = conn.execute(MARK_RUN_CLEARED_SQL, (run_id,)).fetchone()
    except psycopg.Error as exc:
        return (None, f"db: mark run cleared: {db_message(exc)}")
    if marked is not None:
        return ("marked", None)
    return ("already", None)


def run_state_for_dry_run(pool: ConnectionPool, run_id: int) -> tuple[str | None, str | None]:
    """What mark_run_cleared would do, without writing. The lock is held only for the read."""

    try:
        with pool.connection() as conn:
            taken = conn.execute(TRY_RUN_LOCK_SQL, (RUN_LOCK_CLASS_ID, run_id)).fetchone()[0]
            if not taken:
                return ("live", None)
            row = conn.execute(RUN_CLEARED_SQL, (run_id,)).fetchone()
    except psycopg.Error as exc:
        return (None, f"db: read run state: {db_message(exc)}")
    if row is None or not row[0]:
        return ("mark", None)
    return ("already", None)


def count_run_jobs(pool: ConnectionPool, run_id: int) -> tuple[int | None, str | None]:
    try:
        with pool.connection() as conn:
            row = conn.execute(COUNT_RUN_JOBS_SQL, (run_id,)).fetchone()
    except psycopg.Error as exc:
        return (None, f"db: count run jobs: {db_message(exc)}")
    return (row[0], None)


def clear_old_runs(pool: ConnectionPool, cutoff: datetime, dry_run: bool = False,
                   batch_rows: int = RETENTION_BATCH_ROWS) -> tuple[dict, str | None]:
    """Clear the content of every job of a run older than the cut-off, then set its cleared_at.

    A live run is counted and left alone; the next purge picks it up. The marker is written before
    the first batch, so an export refuses a partly cleared run and a later purge finishes it.
    """

    counts = {"runs": 0, "live_runs": 0, "jobs": 0}
    errors = []
    run_ids, error = old_run_ids(pool, cutoff)
    if error:
        return (counts, error)

    for run_id in run_ids:
        if dry_run:
            state, error = run_state_for_dry_run(pool, run_id)
        else:
            state, error = mark_run_cleared(pool, run_id)
        if error:
            errors.append(error)
            continue
        if state == "live":
            counts["live_runs"] += 1
            continue
        if state == "mark" or state == "marked":
            counts["runs"] += 1

        if dry_run:
            jobs, error = count_run_jobs(pool, run_id)
            if error:
                errors.append(error)
                continue
            counts["jobs"] += jobs
            continue

        cleared, error = clear_run_jobs(pool, run_id, batch_rows)
        counts["jobs"] += cleared
        if error:
            errors.append(error)
    return (counts, "; ".join(errors) if errors else None)


def count_old_rows(pool: ConnectionPool, table: str, cutoff: datetime) -> int:
    statement = COUNT_OLD_SQL.format(table=sql.Identifier(table))
    with pool.connection() as conn:
        return conn.execute(statement, (cutoff,)).fetchone()[0]


def delete_old_rows(pool: ConnectionPool, table: str, cutoff: datetime,
                    batch_rows: int = RETENTION_BATCH_ROWS) -> int:
    """Delete old rows of one table in small transactions, skipping rows someone is using."""

    statement = DELETE_OLD_SQL.format(table=sql.Identifier(table))
    total = 0
    while True:
        with pool.connection() as conn:
            deleted = conn.execute(statement, (cutoff, batch_rows)).rowcount
        total += deleted
        if deleted < batch_rows:
            return total


def delete_saved_answers(pool: ConnectionPool, cutoff: datetime, dry_run: bool = False,
                         batch_rows: int = RETENTION_BATCH_ROWS) -> tuple[dict, str | None]:
    """Delete the old saved answers. One table's failure is reported and the rest still run."""

    counts = {}
    errors = []
    for table in SAVED_ANSWER_TABLES:
        try:
            if dry_run:
                counts[table] = count_old_rows(pool, table, cutoff)
            else:
                counts[table] = delete_old_rows(pool, table, cutoff, batch_rows)
        except psycopg.Error as exc:
            counts[table] = 0
            errors.append(f"db: purge {table}: {db_message(exc)}")
    return (counts, "; ".join(errors) if errors else None)


def run_is_live(pool: ConnectionPool, run_id: int) -> tuple[bool | None, str | None]:
    """Whether a resume holds this run's lock right now. The lock is held only for the read."""

    try:
        with pool.connection() as conn:
            taken = conn.execute(TRY_RUN_LOCK_SQL, (RUN_LOCK_CLASS_ID, run_id)).fetchone()[0]
    except psycopg.Error as exc:
        return (None, f"db: read run lock: {db_message(exc)}")
    return (not taken, None)


def purge_csv_files(pool: ConnectionPool, cutoff: datetime, output_dir: str = OUTPUT_DIR,
                    dry_run: bool = False) -> tuple[int, str | None]:
    """Delete output/run_<id>.csv files of cleared old runs, and of no run by the file's own time.

    A file is never taken from a live run: the dry run checks the run lock and leaves it out, and
    the real purge deletes only a run whose cleared_at is already set. A run whose job clearing
    failed is therefore left for the next purge, together with its file.
    """

    if not os.path.isdir(output_dir):
        return (0, None)

    deleted = 0
    errors = []
    file_cutoff = cutoff.timestamp()
    for name in sorted(os.listdir(output_dir)):
        match = CSV_RUN_NAME.match(name)
        if not match:
            continue
        path = os.path.join(output_dir, name)
        if not os.path.isfile(path):
            continue
        run_id = int(match.group(1))
        try:
            with pool.connection() as conn:
                row = conn.execute(RUN_FOR_CSV_SQL, (cutoff, run_id)).fetchone()
        except psycopg.Error as exc:
            errors.append(f"db: purge {name}: {db_message(exc)}")
            continue

        if row is None:
            old = os.path.getmtime(path) < file_cutoff
            take = old
        else:
            old, cleared = row
            if not old:
                continue
            if cleared:
                take = True
            elif dry_run:
                live, error = run_is_live(pool, run_id)
                if error:
                    errors.append(error)
                    continue
                take = not live
            else:
                take = False
        if not take:
            continue
        if dry_run:
            deleted += 1
            continue
        try:
            os.remove(path)
        except OSError as exc:
            errors.append(f"files: purge {name}: {type(exc).__name__}")
            continue
        deleted += 1
    return (deleted, "; ".join(errors) if errors else None)


def purge(pool: ConnectionPool, output_dir: str = OUTPUT_DIR, dry_run: bool = False,
          days: int = RETENTION_DAYS) -> tuple[dict | None, str | None]:
    """Delete complaint texts and answers older than the retention time. Returns (counts, error).

    Order: first the jobs, then the saved answers, then the files. A failure in one part is reported
    and the other parts still run, so the caller exits 1 after the parts that can run have run.
    """

    lock, error = acquire_purge_lock(pool.conninfo)
    if error:
        return (None, error)
    if lock is None:
        counts = zero_counts()
        counts["skipped"] = True
        return (counts, None)

    try:
        cutoff, error = purge_cutoff(pool, days)
        if error:
            return (None, error)

        counts = zero_counts()
        errors = []
        run_counts, run_error = clear_old_runs(pool, cutoff, dry_run)
        counts.update(run_counts)
        if run_error:
            errors.append(run_error)

        saved_counts, saved_error = delete_saved_answers(pool, cutoff, dry_run)
        counts.update(saved_counts)
        if saved_error:
            errors.append(saved_error)

        files, file_error = purge_csv_files(pool, cutoff, output_dir, dry_run)
        counts["csv_files"] = files
        if file_error:
            errors.append(file_error)

        return (counts, "; ".join(errors) if errors else None)
    finally:
        release_purge_lock(lock)
