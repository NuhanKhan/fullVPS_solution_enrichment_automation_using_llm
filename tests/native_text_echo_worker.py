"""Stand-in worker that returns its input as the text, for the large payload test.

Any byte value becomes a character, so more than 1 MB in gives more than 1 MB of JSON out.
"""

import json
import sys


def main() -> None:
    text = sys.stdin.buffer.read().decode("latin-1")
    sys.stdout.write(json.dumps({"text": text, "pages": 1, "error": None}))


if __name__ == "__main__":
    main()
