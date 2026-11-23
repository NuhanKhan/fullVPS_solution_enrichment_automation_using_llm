"""Read one PDF's text in a child process, run as `python -m enrichment.native_text_worker`.

The PDF bytes come in on stdin, one JSON object goes out on stdout: {"text", "pages", "error"}.
Nothing else may reach stdout (pypdf logs to stderr, which the runner drops). The child lowers
its own priority and caps its own memory, so a slow or greedy PDF cannot hurt the run.

This module must not import enrichment.config (it reads the secrets), Mistral or the database.
"""

import json
import logging
import os
import resource
import sys

from enrichment.native_text import extract_native_text

NICE_INCREMENT = 10  # the run and the rest of the server keep the CPU ahead of one PDF
MAX_MEMORY_ENV = "NATIVE_TEXT_MAX_MEMORY_MB"
DEFAULT_MAX_MEMORY_MB = 2048


def lower_priority() -> None:
    """Ask the scheduler to put this child behind the run and the other programs."""

    os.nice(NICE_INCREMENT)


def set_memory_limit() -> None:
    """Cap the address space, so a PDF that needs too much is killed instead of the machine."""

    limit_mb = int(os.environ.get(MAX_MEMORY_ENV, str(DEFAULT_MAX_MEMORY_MB)))
    limit_bytes = limit_mb * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
    except (OSError, ValueError) as exc:
        logging.warning(f"native text worker: no memory limit: {exc}")


def main() -> None:
    lower_priority()
    set_memory_limit()

    pdf_bytes = sys.stdin.buffer.read()
    text, pages, error = extract_native_text(pdf_bytes)
    sys.stdout.write(json.dumps({"text": text, "pages": pages, "error": error}) + "\n")


if __name__ == "__main__":
    main()
