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
    except IOError as e:
        raise OSError(f"failed to read .config file {path}: {e}")
    
    values = {}
    for line_num, line in enumerate(content.splitlines(), 1):
        match = re.fullmatch(r"(CONFIG_\w+)=(.*)", line)
        if match:
            values[match[1]] = match[2]
            continue
        match = re.fullmatch(r"# (CONFIG_\w+) is not set", line)
        if match:
            values[match[1]] = "n"
    return values


# Kconfig keywords start in column 0; allowing leading whitespace also matched
# indented help text such as "  config FOO" inside a help block.
_KCONFIG_SYMBOL_RE = re.compile(r"^(?:menu)?config\s+([A-Za-z0-9_]+)\b")

# Fixtures under scripts/kconfig/tests are not part of the build's symbol
# namespace and contain deliberately bogus declarations.
_SKIP_KCONFIG_DIRS = {"scripts", "tools", "Documentation"}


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
        if _SKIP_KCONFIG_DIRS.intersection(path.relative_to(root).parts):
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    parser.add_argument("fragments", nargs="+")
    parser.add_argument("--localversion", required=True)
    parser.add_argument("--firmware-dir")
    parser.add_argument(
        "--kconfig-root",
        help="Kernel source tree; enables unknown-symbol detection for '=n' requests",
    )
    args = parser.parse_args()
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
