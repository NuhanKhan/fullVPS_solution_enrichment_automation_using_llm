"""Stand-in worker that dies with an exit code, for the runner crash test."""

import sys

EXIT_CODE = 7


def main() -> None:
    sys.stdin.buffer.read()
    sys.exit(EXIT_CODE)


if __name__ == "__main__":
    main()
