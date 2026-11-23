"""Stand-in worker that reports neither text nor an error, for the runner release test."""

import json
import sys


def main() -> None:
    sys.stdin.buffer.read()
    sys.stdout.write(json.dumps({"text": None, "pages": 0, "error": None}))


if __name__ == "__main__":
    main()
