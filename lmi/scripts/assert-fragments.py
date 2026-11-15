#!/usr/bin/env python3
"""Reject fragment requests that Kconfig discarded or changed silently."""

import argparse
import json
import re
from pathlib import Path


def read_config(path):
    """Read a kernel .config file and extract configuration key=value pairs.

    Args:
        path: Path to .config file

    Returns:
        Dict mapping CONFIG_* keys to their values

    Raises:
        OSError: If file cannot be read
    """
    if not Path(path).exists():
        raise OSError(f".config file not found: {path}")

    try:
        content = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as e:
        raise OSError(f"failed to read .config file {path}: {e}")

    values = {}
    for line in content.splitlines():
        match = re.fullmatch(r"(CONFIG_\w+)=(.*)", line)
        if match:
            values[match[1]] = match[2]
            continue
        match = re.fullmatch(r"# (CONFIG_\w+) is not set", line)
        if match:
            values[match[1]] = "n"
    return values


# Kconfig keywords may be indented: every `config` entry nested in a `choice`
# block (e.g. security/Kconfig's DEFAULT_SECURITY_*) or in an `if` block is
# indented with a tab, and a few trees indent with a space.  Anchoring at
# column 0 therefore reported real symbols as "not declared".  Allowing
# leading whitespace also picks up a handful of help-text words ("config
# option from ..."), which is harmless: those names are not real symbols, so
# they can only suppress an unknown-symbol diagnostic for a name nobody uses.
# `--self-test` pins both behaviours.
_KCONFIG_SYMBOL_RE = re.compile(r"^\s*(?:menu)?config\s+([A-Za-z0-9_]+)\b")

# Fixtures under scripts/kconfig/tests are not part of the build's symbol
# namespace and contain deliberately bogus declarations.
_SKIP_KCONFIG_PATHS = (("scripts", "kconfig", "tests"), ("tools",), ("Documentation",))


def declared_symbols(kconfig_root):
    """Return every symbol declared by a ``config``/``menuconfig`` entry.

    Scanning the Kconfig tree lets the validator tell "this symbol is really
    disabled" apart from "this symbol does not exist at all" (typically a typo
    or a fragment written for a different kernel version).  Without the scan a
    requested ``=n`` for an unknown name looks identical to a legitimate
    dependency-disabled symbol and is silently accepted.
    """
    symbols = set()
    root = Path(kconfig_root)
    for path in root.rglob("Kconfig*"):
        parts = path.relative_to(root).parts
        if any(parts[:len(prefix)] == prefix for prefix in _SKIP_KCONFIG_PATHS):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            match = _KCONFIG_SYMBOL_RE.match(line)
            if match:
                # Callers compare CONFIG_-prefixed names, exactly like the
                # fragment and .config keys.
                symbols.add("CONFIG_" + match.group(1))
    return symbols


def mismatches(config, fragments, localversion, firmware_dir=None, kconfig_root=None):
    wanted = {}
    for fragment in fragments:
        wanted.update(read_config(fragment))
    wanted["CONFIG_LOCALVERSION"] = json.dumps(localversion, ensure_ascii=False)
    if firmware_dir is not None:
        wanted["CONFIG_EXTRA_FIRMWARE_DIR"] = json.dumps(firmware_dir, ensure_ascii=False)
    actual = read_config(config)
    declared = declared_symbols(kconfig_root) if kconfig_root else None
    failures = []
    for symbol, expected in wanted.items():
        found = actual.get(symbol)
        if expected == "n" and found is None:
            if declared is not None and symbol not in declared:
                failures.append(
                    f"{symbol}: requested 'n' but no Kconfig entry declares this symbol "
                    "(typo or stale fragment?)"
                )
            continue
        if (symbol == "CONFIG_EXTRA_FIRMWARE_DIR" and found is None
                and actual.get("CONFIG_EXTRA_FIRMWARE", '""') == '""'):
            continue
        if found != expected:
            failures.append(f"{symbol}: requested {expected}, effective {found or '<absent>'}")
    return failures


def self_test(kconfig_root=None):
    """Pin the Kconfig scanner against the regressions this script has had.

    Covers the CFG-01 bug: `config` entries nested in `choice`/`if` blocks are
    indented, so a column-0 anchor silently dropped them and any fragment
    requesting such a symbol was reported as "no Kconfig entry declares this
    symbol".  With --kconfig-root the real security/Kconfig declarations are
    checked too.
    """
    cases = (
        ("config FOO", "FOO"),
        ("menuconfig BAR", "BAR"),
        ("\tconfig DEFAULT_SECURITY_SELINUX", "DEFAULT_SECURITY_SELINUX"),
        ("\tmenuconfig CHOICE_MENU", "CHOICE_MENU"),
        (" config SPACE_INDENTED", "SPACE_INDENTED"),
    )
    for line, expected in cases:
        match = _KCONFIG_SYMBOL_RE.match(line)
        if match is None or match.group(1) != expected:
            raise SystemExit(f"FATAL: self-test: {line!r} should declare {expected!r}")
    for line in ("config", "configurable", "  config ", "help text about config FOO"):
        if _KCONFIG_SYMBOL_RE.match(line) is not None:
            raise SystemExit(f"FATAL: self-test: {line!r} must not declare a symbol")

    if kconfig_root is None:
        return
    security = Path(kconfig_root) / "security" / "Kconfig"
    if not security.is_file():
        return
    declared = declared_symbols(kconfig_root)
    wanted = {
        "CONFIG_" + match.group(1)
        for match in re.finditer(r"(?m)^\s*config\s+(DEFAULT_SECURITY_\w+)",
                                 security.read_text(encoding="utf-8", errors="replace"))
    }
    if not wanted:
        raise SystemExit("FATAL: self-test: security/Kconfig declares no DEFAULT_SECURITY_* symbol")
    missing = sorted(wanted - declared)
    if missing:
        raise SystemExit(
            "FATAL: self-test: choice-nested symbols reported as undeclared: "
            + ", ".join(missing)
        )
    print(f"  [OK] self-test: {len(wanted)} DEFAULT_SECURITY_* choice symbols declared")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?")
    parser.add_argument("fragments", nargs="*")
    parser.add_argument("--localversion")
    parser.add_argument("--firmware-dir")
    parser.add_argument(
        "--kconfig-root",
        help="Kernel source tree; enables unknown-symbol detection for '=n' requests",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the scanner's own regression checks and exit",
    )
    args = parser.parse_args()
    if args.self_test:
        self_test(args.kconfig_root)
        print("  [OK] assert-fragments self-test passed")
        raise SystemExit(0)
    if not args.config or not args.fragments:
        parser.error("config and at least one fragment are required")
    if args.localversion is None:
        parser.error("--localversion is required")
    try:
        failures = mismatches(
            args.config,
            args.fragments,
            args.localversion,
            args.firmware_dir,
            kconfig_root=args.kconfig_root,
        )
    except OSError as exc:
        raise SystemExit(f"FATAL: cannot validate configuration fragments: {exc}") from exc
    if failures:
        raise SystemExit("FATAL: Kconfig did not honor the requested fragments:\n" + "\n".join(failures))
    print("  [OK] All requested configuration fragments are effective")
