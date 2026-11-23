"""Stand-in worker that writes something that is not JSON to stdout, for the bad output test."""

import sys

BAD_OUTPUT = "this is not json"


def main() -> None:
    sys.stdin.buffer.read()
    sys.stdout.write(BAD_OUTPUT)


if __name__ == "__main__":
    main()
