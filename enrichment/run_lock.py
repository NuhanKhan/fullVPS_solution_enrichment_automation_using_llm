import psycopg

# Fixed namespace for the run locks. PostgreSQL advisory locks are (class id, object id) pairs,
# so this keeps run ids apart from any other advisory lock the database may use.
RUN_LOCK_CLASS_ID = 482013

LOCK_SQL = "SELECT pg_try_advisory_lock(%s, %s)"


def acquire_run_lock(database_url: str, run_id: int) -> tuple[psycopg.Connection | None, str | None]:
    """Take the run's advisory lock on a connection of its own, so one process works on a run.

    The lock lives as long as the connection and PostgreSQL drops it when the process dies, also
    when it is killed, which is what lets a resume pick up a crashed run right away. The connection
    is its own and not from the pool, because a board runs several files at once and the pool is
    small. Returns (connection, None) or (None, error).
    """

    try:
        connection = psycopg.connect(database_url, autocommit=True)
    except psycopg.Error as exc:
        return (None, f"db: acquire run lock: {exc}")

    try:
        taken = connection.execute(LOCK_SQL, (RUN_LOCK_CLASS_ID, run_id)).fetchone()[0]
    except psycopg.Error as exc:
        connection.close()
        return (None, f"db: acquire run lock: {exc}")

    if not taken:
        connection.close()
        return (None, f"resume: run {run_id} is being worked on by another process")
    return (connection, None)


def release_run_lock(connection: psycopg.Connection) -> None:
    """Close the lock connection. PostgreSQL releases the advisory lock with it."""

    connection.close()


def acquire_run_locks(database_url: str,
                      run_ids: list[int]) -> tuple[psycopg.Connection | None, str | None]:
    """Take every run's advisory lock on one connection, in id order.

    When one run is already being worked on, the locks already taken on this connection are
    released with it and (None, error) is returned. Returns (connection, None) when every run is
    locked. Closing the connection releases all of them.
    """

    try:
        connection = psycopg.connect(database_url, autocommit=True)
    except psycopg.Error as exc:
        return (None, f"db: acquire run lock: {exc}")

    for run_id in sorted(run_ids):
        try:
            taken = connection.execute(LOCK_SQL, (RUN_LOCK_CLASS_ID, run_id)).fetchone()[0]
        except psycopg.Error as exc:
            connection.close()
            return (None, f"db: acquire run lock: {exc}")
        if not taken:
            connection.close()
            return (None, f"resume: run {run_id} is being worked on by another process")
    return (connection, None)
