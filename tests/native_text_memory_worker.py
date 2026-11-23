"""Stand-in worker that uses more memory than its limit allows, for the runner out of memory test.

The limit is the one the runner passes to every child, so a leak in that environment is visible here too.
"""

import os
import resource
import sys

LIMIT_ENV = "NATIVE_TEXT_MAX_MEMORY_MB"
OVER_LIMIT_FACTOR = 8

# Size of a bytearray is address space. Small enough that the limit is what stops it, not the machine.
MIN_ALLOCATION_BYTES = 1024 * 1024 * 1024


def main() -> None:
    limit_mb = int(os.environ[LIMIT_ENV])
    limit_bytes = limit_mb * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    allocation = max(limit_bytes * OVER_LIMIT_FACTOR, MIN_ALLOCATION_BYTES)
    blob = bytearray(allocation)
    sys.stdout.write(f"allocated {len(blob)}")


if __name__ == "__main__":
    main()
