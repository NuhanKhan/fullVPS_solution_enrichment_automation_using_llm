import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

CREATE_RUN_SQL = (
    "INSERT INTO runs (sheet_id, input_tab, output_tab, expert, settings, status) "
    "VALUES (%s, %s, %s, %s, %s, 'running') RETURNING id"
)

ADD_JOBS_SQL = "INSERT INTO jobs (run_id, row_index, input_row, no_ocr) VALUES (%s, %s, %s, %s)"

CLAIM_JOB_SQL = (
    "SELECT id FROM jobs "
    "WHERE run_id = %s AND status = 'queued' "
    "ORDER BY row_index "
    "LIMIT 1 "
    "FOR UPDATE SKIP LOCKED"
)

MARK_WORKING_SQL = (
    "UPDATE jobs SET status = 'working', started_at = now(), attempts = attempts + 1 "
    "WHERE id = %s "
    "RETURNING id, run_id, row_index, input_row, attempts, no_ocr"
)

FINISH_JOB_SQL = (
    "UPDATE jobs "
    "SET status = 'done', output_rows = %s, cost = cost + %s, error = %s, finished_at = now() "
    "WHERE id = %s"
)

REQUEUE_WORKING_SQL = (
    "UPDATE jobs "
    "SET status = 'queued', started_at = NULL "
    "WHERE run_id = %s AND status = 'working'"
)

REQUEUE_JOB_SQL = (
    "UPDATE jobs SET status = 'queued', started_at = NULL, cost = cost + %s "
    "WHERE id = %s AND status = 'working'"
)

RUN_PROGRESS_SQL = (
    "SELECT status, count(*), coalesce(sum(cost), 0) "
    "FROM jobs "
    "WHERE run_id = %s "
    "GROUP BY status"
)

FINISH_RUN_SQL = "UPDATE runs SET status = %s, finished_at = now() WHERE id = %s"

SET_RUN_OUTPUT_TAB_SQL = "UPDATE runs SET output_tab = %s WHERE id = %s"

GET_RUN_SQL = (
    "SELECT id, sheet_id, input_tab, output_tab, expert, settings, status, cleared_at "
    "FROM runs WHERE id = %s"
)

QUEUED_JOBS_SQL = (
    "SELECT input_row FROM jobs WHERE run_id = %s AND status IN ('queued', 'working') "
    "ORDER BY row_index"
)

RUN_OUTPUT_SQL = "SELECT output_rows FROM jobs WHERE run_id = %s ORDER BY row_index"

RUN_JOBS_SQL = "SELECT output_rows, input_row, error FROM jobs WHERE run_id = %s ORDER BY row_index"

RETRY_JOBS_SQL = (
    "SELECT j.id, j.row_index, j.status, j.output_rows, j.input_row, j.error, j.cost, j.attempts, "
    "(SELECT s.detail FROM job_steps s "
    "WHERE s.job_id = j.id AND s.step = 'native_text' AND s.status = 'ok' "
    "ORDER BY s.id DESC LIMIT 1) AS native_text "
    "FROM jobs j WHERE j.run_id = %s ORDER BY j.row_index"
)

REQUEUE_JOBS_SQL = (
    "UPDATE jobs SET status = 'queued', started_at = NULL "
    "WHERE run_id = %s AND id = ANY(%s) AND status = 'done'"
)

START_RETRY_RUN_SQL = "UPDATE runs SET status = 'running', finished_at = NULL WHERE id = %s"

SET_RETRY_GUARD_SQL = (
    "UPDATE runs SET settings = jsonb_set(coalesce(settings, '{}'::jsonb), '{retry_guard}', %s) "
    "WHERE id = %s"
)

CLEAR_RETRY_GUARD_SQL = (
    "UPDATE runs SET settings = coalesce(settings, '{}'::jsonb) - 'retry_guard' WHERE id = %s"
)


def create_run(
    pool: ConnectionPool,
    sheet_id: str,
    input_tab: str,
    output_tab: str | None,
    expert: str,
    settings: dict | None,
) -> tuple[int | None, str | None]:
    stored_settings = Jsonb(settings) if settings is not None else None
    try:
        with pool.connection() as conn:
            row = conn.execute(
                CREATE_RUN_SQL,
                (sheet_id, input_tab, output_tab, expert, stored_settings),
            ).fetchone()
    except psycopg.Error as exc:
        return None, f"db: create run: {exc}"
    return row[0], None


def add_jobs(pool: ConnectionPool, run_id: int, rows: list[dict],
             no_ocr_rows: set[int] | None = None) -> tuple[int | None, str | None]:
    """Queue the given sheet rows. no_ocr_rows holds the row_index of rows that may not pay OCR."""

    if not rows:
        return 0, None
    if no_ocr_rows is None:
        no_ocr_rows = set()
    params = []
    for row in rows:
        params.append((run_id, row["row_index"], Jsonb(row), row["row_index"] in no_ocr_rows))
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.executemany(ADD_JOBS_SQL, params)
    except psycopg.Error as exc:
        return None, f"db: add jobs: {exc}"
    return len(rows), None


def claim_job(pool: ConnectionPool, run_id: int) -> tuple[dict | None, str | None]:
    """Take the next queued job of the run and count the attempt. (None, None) when the queue is empty."""

    try:
        with pool.connection() as conn:
            claimed = conn.execute(CLAIM_JOB_SQL, (run_id,)).fetchone()
            if claimed is None:
                return None, None
            row = conn.execute(MARK_WORKING_SQL, (claimed[0],)).fetchone()
    except psycopg.Error as exc:
        return None, f"db: claim job: {exc}"
    job = {
        "id": row[0],
        "run_id": row[1],
        "row_index": row[2],
        "input_row": row[3],
        "attempt": row[4],
        "no_ocr": row[5],
    }
    return job, None


def finish_job(
    pool: ConnectionPool,
    job_id: int,
    output_rows: list[dict] | None,
    cost: float,
    error: str | None,
) -> tuple[bool | None, str | None]:
    stored_output = Jsonb(output_rows) if output_rows is not None else None
    try:
        with pool.connection() as conn:
            conn.execute(FINISH_JOB_SQL, (stored_output, cost, error, job_id))
    except psycopg.Error as exc:
        return None, f"db: finish job: {exc}"
    return True, None


def requeue_working(pool: ConnectionPool, run_id: int) -> tuple[int | None, str | None]:
    """Put every working job of a run back in the queue, right away.

    Only called while this process holds the run lock, so no other worker can be running them:
    a working job belongs to a process that died or stopped before it could finish the row.
    """

    try:
        with pool.connection() as conn:
            cursor = conn.execute(REQUEUE_WORKING_SQL, (run_id,))
            count = cursor.rowcount
    except psycopg.Error as exc:
        return None, f"db: requeue working: {exc}"
    return count, None


def requeue_job(pool: ConnectionPool, job_id: int, cost: float = 0.0) -> tuple[bool | None, str | None]:
    """Put one claimed job back in the queue and keep the cost it already paid for."""

    try:
        with pool.connection() as conn:
            conn.execute(REQUEUE_JOB_SQL, (cost, job_id))
    except psycopg.Error as exc:
        return None, f"db: requeue job: {exc}"
    return True, None


def run_progress(pool: ConnectionPool, run_id: int) -> tuple[dict | None, str | None]:
    progress = {"queued": 0, "working": 0, "done": 0, "cost": 0.0}
    try:
        with pool.connection() as conn:
            rows = conn.execute(RUN_PROGRESS_SQL, (run_id,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: run progress: {exc}"
    for status, count, cost in rows:
        if status in progress:
            progress[status] = count
        progress["cost"] += float(cost)
    return progress, None


def finish_run(pool: ConnectionPool, run_id: int, status: str) -> tuple[bool | None, str | None]:
    try:
        with pool.connection() as conn:
            conn.execute(FINISH_RUN_SQL, (status, run_id))
    except psycopg.Error as exc:
        return None, f"db: finish run: {exc}"
    return True, None


def set_run_output_tab(pool: ConnectionPool, run_id: int, output_tab: str) -> tuple[bool | None, str | None]:
    """Change where the export writes before it runs. The job board uses it to spare an old Output tab."""

    try:
        with pool.connection() as conn:
            conn.execute(SET_RUN_OUTPUT_TAB_SQL, (output_tab, run_id))
    except psycopg.Error as exc:
        return None, f"db: set run output tab: {exc}"
    return True, None


def get_run(pool: ConnectionPool, run_id: int) -> tuple[dict | None, str | None]:
    """One run with the expert and settings it was created with. (None, None) for an unknown id."""

    try:
        with pool.connection() as conn:
            row = conn.execute(GET_RUN_SQL, (run_id,)).fetchone()
    except psycopg.Error as exc:
        return None, f"db: get run: {exc}"

    if row is None:
        return None, None

    run = {
        "id": row[0],
        "sheet_id": row[1],
        "input_tab": row[2],
        "output_tab": row[3],
        "expert": row[4],
        "settings": row[5],
        "status": row[6],
        "cleared_at": row[7],
    }
    return run, None


def queued_jobs(pool: ConnectionPool, run_id: int) -> tuple[list[dict] | None, str | None]:
    """The input rows of the jobs still queued or working, in row order."""

    try:
        with pool.connection() as conn:
            rows = conn.execute(QUEUED_JOBS_SQL, (run_id,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: queued jobs: {exc}"
    return [row[0] for row in rows], None


def run_output(pool: ConnectionPool, run_id: int) -> tuple[list[dict] | None, str | None]:
    try:
        with pool.connection() as conn:
            rows = conn.execute(RUN_OUTPUT_SQL, (run_id,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: run output: {exc}"
    output = []
    for row in rows:
        if row[0] is not None:
            output.extend(row[0])
    return output, None


def run_jobs(pool: ConnectionPool, run_id: int) -> tuple[list[dict] | None, str | None]:
    """Every job of a run in row order, with its output, input row and error.

    A job that a worker crashed on has output_rows NULL and an error. A job that was never claimed
    (a stopped run) has both NULL and must stay out of the export.
    """

    try:
        with pool.connection() as conn:
            rows = conn.execute(RUN_JOBS_SQL, (run_id,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: run jobs: {exc}"

    jobs = []
    for row in rows:
        jobs.append({"output_rows": row[0], "input_row": row[1], "error": row[2]})
    return jobs, None


def run_jobs_for_retry(pool: ConnectionPool, run_id: int) -> tuple[list[dict] | None, str | None]:
    """Every job of a run with its id, status, attempts and newest native_text detail, for a retry.

    One query, including the detail subquery: an old run with no job_steps simply has None there.
    """

    try:
        with pool.connection() as conn:
            rows = conn.execute(RETRY_JOBS_SQL, (run_id,)).fetchall()
    except psycopg.Error as exc:
        return None, f"db: retry jobs: {exc}"

    jobs = []
    for row in rows:
        jobs.append({
            "id": row[0],
            "row_index": row[1],
            "status": row[2],
            "output_rows": row[3],
            "input_row": row[4],
            "error": row[5],
            "cost": float(row[6]),
            "attempts": row[7],
            "native_text": row[8],
        })
    return jobs, None


def start_retry(pool: ConnectionPool, run_id: int, job_ids: list[int]) -> tuple[int | None, str | None]:
    """Put exactly these finished jobs back in the queue and make the run running again.

    The old output rows, error and cost stay on the job until it is finished again, so a crash
    between the two writes loses nothing and --resume continues. One transaction for both changes.
    """

    if not job_ids:
        return 0, None
    try:
        with pool.connection() as conn:
            cursor = conn.execute(REQUEUE_JOBS_SQL, (run_id, job_ids))
            count = cursor.rowcount
            if count != len(job_ids):
                conn.rollback()
                return (None, f"db: start retry: {count} of {len(job_ids)} failed jobs exist")
            conn.execute(START_RETRY_RUN_SQL, (run_id,))
    except psycopg.Error as exc:
        return None, f"db: start retry: {exc}"
    return count, None


def set_retry_guard(pool: ConnectionPool, run_id: int, guard: dict) -> tuple[bool | None, str | None]:
    """Remember what the exported tab held, so the retry never overwrites a hand-edited tab."""

    try:
        with pool.connection() as conn:
            conn.execute(SET_RETRY_GUARD_SQL, (Jsonb(guard), run_id))
    except psycopg.Error as exc:
        return None, f"db: set retry guard: {exc}"
    return True, None


def clear_retry_guard(pool: ConnectionPool, run_id: int) -> tuple[bool | None, str | None]:
    try:
        with pool.connection() as conn:
            conn.execute(CLEAR_RETRY_GUARD_SQL, (run_id,))
    except psycopg.Error as exc:
        return None, f"db: clear retry guard: {exc}"
    return True, None
