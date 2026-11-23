"""Stand-in worker that never finishes, for the runner time-out tests.

The input is the path of a file where the child writes its own process id, so the test can check
that the process is gone afterwards.
"""

import json
import os
import sys
import time

SLEEP_SECONDS = 30


def main() -> None:
    pid_path = sys.stdin.buffer.read().decode()
    with open(pid_path, "w", encoding="ascii") as pid_file:
        pid_file.write(str(os.getpid()))
    time.sleep(SLEEP_SECONDS)
    sys.stdout.write(json.dumps({"text": "too late", "pages": 1, "error": None}))


if __name__ == "__main__":
    main()
