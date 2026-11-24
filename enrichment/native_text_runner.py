"""Read a PDF's text in a short lived child process, with a limit on how many run at once.

Threads share one interpreter lock, so pypdf read every PDF one at a time and one slow PDF held
up every other row. One child process per PDF uses the CPUs, can be killed on a time-out, and a
crash or a memory blow-up stays inside the child.

The child gets an environment without the secrets: only what Python needs to start and find the
code. The input is the PDF bytes, the output is one JSON object with {"text", "pages", "error"}.
"""

import json
import os
import subprocess
import sys
import threading
import time

from enrichment.config import (
    NATIVE_TEXT_MAX_MEMORY_MB,
    NATIVE_TEXT_PROCESSES,
    NATIVE_TEXT_TIMEOUT,
)

WORKER_MODULE = "enrichment.native_text_worker"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_LIMIT_ENV = "NATIVE_TEXT_MAX_MEMORY_MB"

# The child only needs these; secrets and DATABASE_URL never reach it
CHILD_ENV_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT",
)

STDERR_DETAIL_CHARS = 200

# Shared by every worker thread, so no more than NATIVE_TEXT_PROCESSES children run at once
_SLOTS = threading.BoundedSemaphore(NATIVE_TEXT_PROCESSES)


def child_env() -> dict[str, str]:
    """The environment of a child: Python's own variables plus the memory cap, nothing secret."""

    env = {}
    for key in CHILD_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env[MEMORY_LIMIT_ENV] = str(NATIVE_TEXT_MAX_MEMORY_MB)
    return env


def elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def last_stderr_line(stderr: bytes) -> str:
    """The last non-empty line of stderr, for a child that died before it could explain itself."""

    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    if not lines:
        return ""
    return lines[-1][:STDERR_DETAIL_CHARS]


def reader_failed(error: str) -> bool:
    """True when pypdf itself gave up on the PDF, not when the child was killed, crashed or never ran."""

    return not error.startswith(("timed out", "worker "))


def parse_reply(stdout: bytes, exit_code: int) -> tuple[str | None, int, str | None]:
    """The three values the child sent, or an error that says what came back instead."""

    try:
        reply = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return (None, 0, f"worker printed bad JSON (exit code {exit_code}): {exc}")
    if not isinstance(reply, dict):
        return (None, 0, f"worker printed bad JSON (exit code {exit_code}): not an object")

    error = reply.get("error")
    if error:
        return (None, 0, str(error))

    text = reply.get("text")
    if text is None:
        return (None, 0, f"worker printed no text (exit code {exit_code})")

    return (text, int(reply.get("pages") or 0), None)


def read_native_text(pdf_bytes: bytes) -> tuple[str | None, int, str | None, int, int]:
    """Read one PDF in a child process.

    Returns (text, page_count, error, waited_ms, run_ms). Waiting is time spent for a free slot,
    run time is the child itself. The slot is always released. Never raises for a child failure.
    """

    wait_started = time.monotonic()
    _SLOTS.acquire()
    waited_ms = elapsed_ms(wait_started)
    run_started = time.monotonic()

    try:
        command = [sys.executable, "-m", WORKER_MODULE]
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=REPO_ROOT,
                env=child_env(),
            )
        except OSError as exc:
            return (None, 0, f"worker could not start: {exc}", waited_ms, elapsed_ms(run_started))

        try:
            stdout, stderr = process.communicate(pdf_bytes, timeout=NATIVE_TEXT_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return (None, 0, f"timed out after {NATIVE_TEXT_TIMEOUT} s", waited_ms, elapsed_ms(run_started))

        if process.returncode != 0:
            message = f"worker exited with code {process.returncode}"
            detail = last_stderr_line(stderr)
            if detail:
                message = f"{message}: {detail}"
            return (None, 0, message, waited_ms, elapsed_ms(run_started))

        text, pages, error = parse_reply(stdout, process.returncode)
        return (text, pages, error, waited_ms, elapsed_ms(run_started))
    finally:
        _SLOTS.release()
