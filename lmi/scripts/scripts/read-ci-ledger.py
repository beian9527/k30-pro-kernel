#!/usr/bin/env python3
"""Select the current ABI record for the checked-out kernel.

Thin compatibility wrapper around ``kernel_ledger.py`` (the single ledger
parser).  It keeps the historical CLI and module-level ``select_current()``
API used by ``.github/workflows/build.yml`` and the offline regression tests.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kernel_ledger  # noqa: E402


def select_current(path: str, kernel_commit: str) -> dict:
    """Return {abi, release, config_sha256} for the unique current ledger row.

    Raises ``ValueError`` when the ledger is malformed or the row does not
    describe *kernel_commit*, and ``OSError`` when the file cannot be read.
    """
    entry = kernel_ledger.select_current(path, kernel_commit)
    return {
        "abi": str(entry.abi),
        "release": entry.release,
        "config_sha256": entry.config_sha256,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Select a complete, immutable current ABI record for the checked-out kernel.",
        epilog="Output: key=value pairs for each ABI field (abi, release, config_sha256)",
    )
    parser.add_argument("ledger", metavar="LEDGER", help="Path to kernel-abi.ledger file")
    parser.add_argument(
        "kernel_commit",
        metavar="KERNEL_COMMIT",
        help="Expected git commit SHA-1 (12-40 hex characters)",
    )
    args = parser.parse_args()

    try:
        result = select_current(args.ledger, args.kernel_commit)
    except (OSError, ValueError) as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1
    for key, value in result.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
