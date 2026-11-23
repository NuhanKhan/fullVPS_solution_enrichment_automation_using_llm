"""Stand-in worker that records when it started and ended, for the concurrency limit test.

The input is the path of a shared log file. Each line is "S <epoch seconds>" at start and
"E <epoch seconds>" at end. One os.write per line keeps lines whole across processes.
"""

import json
import os
import sys
import time

SLEEP_SECONDS = 0.4


def append(log_path: str, line: str) -> None:
    handle = os.open(log_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(handle, line.encode("ascii"))
    finally:
        os.close(handle)


def main() -> None:
    log_path = sys.stdin.buffer.read().decode()
    append(log_path, f"S {time.time():.6f}\n")
    time.sleep(SLEEP_SECONDS)
    append(log_path, f"E {time.time():.6f}\n")
    sys.stdout.write(json.dumps({"text": "done", "pages": 1, "error": None}))


if __name__ == "__main__":
    main()
