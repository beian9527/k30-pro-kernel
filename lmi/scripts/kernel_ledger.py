#!/usr/bin/env python3
"""Canonical parser/validator for ``configs/kernel-abi.ledger``.

This module is the single source of truth for the ABI ledger format.  It is
shared by (a) the kernel repo scripts ``build-kernel.sh`` and
``package-deb.sh`` and (b) the integration repo scripts
``packaging/lmi-kernel/build.sh``, ``packaging/build-all.sh`` and
``scripts/check-baseline.py``.  Keeping one implementation means the release
gate, the build gate and the packaging gate can never disagree about what a
valid ledger row is.

Ledger format (one row per line, ``#`` starts a comment line)::

    <ABI> | <KERNELRELEASE> | <GIT_COMMIT> | <CONFIG_SHA256> | <DATE> | <STATUS> | <DESCRIPTION>

Rules enforced here:

* exactly seven ``|``-separated fields, surrounding whitespace ignored;
* ABI is a positive integer, unique, and rows are strictly ascending;
* KERNELRELEASE embeds the build identity: from ``ABI_IN_RELEASE_MIN_ABI``
  (61) on it is ``<upstream>-<ABI>-<line>-<dev>`` (``7.3.3-61-stable-lmi``,
  the Debian ``<version>-<abi>-<flavour>`` shape). Rows registered before the
  cutover keep their historical names: ``<upstream>-lmi<ABI>`` or
  ``<upstream>-stable-lmi``;
  a release that omits the ABI is rejected for ABI 61 and later;
* GIT_COMMIT is 12-40 lowercase hex characters; the ``current`` row must
  carry the full 40 character commit;
* CONFIG_SHA256 is 64 lowercase hex characters;
* DATE is ``YYYY-MM-DD``;
* STATUS is ``current`` or ``superseded``, and exactly one row is current.

Config-hash scheme (ABI 38 and later)
-------------------------------------
``CONFIG_SHA256`` for ABI >= 38 is the sha256 of the *normalized* merged
``.config``: compiler/toolchain identity lines (``CONFIG_CC_VERSION_TEXT``,
``CONFIG_GCC_VERSION``, ``CONFIG_LD_VERSION`` ...) are dropped before hashing.
Those lines only describe the build host; before this change, rebuilding the
identical configuration on a CI runner with a newer gcc produced a different
hash (observed: ``6f5486b7...`` -> ``6607334e...``) and aborted the build with
a false "unregistered configuration" error.

ABI 40 additionally drops ``CONFIG_PAHOLE_HAS_*`` only when
``CONFIG_DEBUG_INFO_BTF`` is disabled. ABI 38/39 retain their original policy;
pass ``hash-config --abi 39`` to reproduce their historical hashes.

ABI ``TOOLCHAIN_PREFIX_MIN_ABI`` (67) and later also drop the whole family of
compiler/assembler/linker *probe* symbols (``CONFIG_CC_IS_*``, ``CONFIG_CC_CAN_*``,
``CONFIG_CC_HAS_*``, ``CONFIG_AS_IS_*``, ``CONFIG_AS_HAS_*``, ``CONFIG_LD_IS_*``,
``CONFIG_LD_CAN_*``, ``CONFIG_RUSTC_*``, ``CONFIG_CLANG_*``, ``CONFIG_LLD_*``,
``CONFIG_BFD_*``, ``CONFIG_GCC<major>*``).  They are produced by Kconfig
capability tests against the build host, so the same configuration produced a
different hash on a runner with a newer binutils (the same class of false
"unregistered configuration" failure as the explicit toolchain keys).  Earlier
rows keep their original key list so their recorded hashes stay reproducible.

Rows registered before ABI 38 were hashed the old way (raw ``.config``).
Backwards-compatible policy:

* superseded legacy rows are historical records and are never re-verified;
* a *current* legacy row is still verified with the raw hash, and if only the
  toolchain lines differ it is accepted with an explicit transition warning;
* every row from ABI 38 on must match the normalized hash.

Use ``hash-config`` to compute the value to register for a new ABI::

    python3 lmi/scripts/kernel_ledger.py hash-config out/.config --abi 69

CLI (kept intentionally small so shell callers stay simple)::

    kernel_ledger.py show    --ledger P [--abi N] [--allow-superseded] [--latest]
                             [--format shell|json|value] [--field NAME]
    kernel_ledger.py check   --ledger P
    kernel_ledger.py hash-config PATH --abi N [--raw]
    kernel_ledger.py hash-scheme [--abi N]
    kernel_ledger.py releases  --ledger P
    kernel_ledger.py verify-config --ledger P --config PATH [--abi N]
                             [--allow-superseded] [--bypass] [--quiet]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

#: Ledger rows below this ABI were registered with the legacy raw-.config hash.
NORMALIZED_HASH_MIN_ABI = 38

#: Scheme token recorded in ``.build-complete`` as ``config_hash_scheme=`` and
#: required by ``package-deb.sh``.  Shell callers must not hardcode it; ask
#: ``kernel_ledger.py hash-scheme --abi N`` instead.
LEDGER_CONFIG_HASH_SCHEME = "normalized"

#: .config lines that describe the build toolchain instead of the configuration.
TOOLCHAIN_CONFIG_KEYS = frozenset(
    {
        "CONFIG_CC_VERSION_TEXT",
        "CONFIG_CC_VERSION",
        "CONFIG_GCC_VERSION",
        "CONFIG_CLANG_VERSION",
        "CONFIG_LD_VERSION",
        "CONFIG_AS_VERSION",
        "CONFIG_PAHOLE_VERSION",
        "CONFIG_RUSTC_VERSION",
        "CONFIG_RUSTC_VERSION_TEXT",
    }
)

#: Kconfig *capability probe* symbols: they answer "can this toolchain do X?" and
#: change whenever the build host is upgraded.  Applied from
#: ``TOOLCHAIN_PREFIX_MIN_ABI`` on; see the module docstring.
TOOLCHAIN_CONFIG_PREFIXES = (
    "CONFIG_CC_IS_",
    "CONFIG_CC_CAN_",
    "CONFIG_CC_HAS_",
    "CONFIG_AS_IS_",
    "CONFIG_AS_HAS_",
    "CONFIG_LD_IS_",
    "CONFIG_LD_CAN_",
    "CONFIG_RUSTC_",
    "CONFIG_CLANG_",
    "CONFIG_LLD_",
    "CONFIG_BFD_",
    "CONFIG_NON_CONST_ULEB128",
)

#: ``CONFIG_GCC<major>...`` capability probes (``CONFIG_GCC10_NO_ARRAY_BOUNDS``).
#: Deliberately not the bare ``CONFIG_GCC_`` prefix: ``CONFIG_GCC_PLUGIN_*``
#: selects real hardening plugins and must stay part of the hash.
TOOLCHAIN_CONFIG_PATTERNS = (re.compile(r"CONFIG_GCC[0-9][A-Za-z0-9_]*"),)

#: ABI from which the capability-probe blacklist applies.  Rows below it keep
#: the original explicit key list so their recorded hashes stay reproducible.
TOOLCHAIN_PREFIX_MIN_ABI = 67

STATUSES = frozenset({"current", "superseded"})

_ABI_RE = re.compile(r"[1-9][0-9]*")
_COMMIT_RE = re.compile(r"[0-9a-f]{12,40}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: First ABI whose release name must embed the build identity.
#: Up to ABI 60 the release was ``7.3.3-stable-lmi`` for every rebuild, so
#: ``/lib/modules/<release>`` and the package version were overwritten in
#: place; with MODVERSIONS off a rolled-back kernel then loaded modules from
#: the newer build. From 61 on the ABI is part of the release string.
ABI_IN_RELEASE_MIN_ABI = 61

#: Canonical KERNELRELEASE shape.  Byte-for-byte equivalent to ``LMI_RELEASE_RE``
#: in ``lmi/scripts/source-state.sh`` (the shell authority); keep both in sync:
#:   <upstream>-<ABI>-stable-lmi | <upstream>-stable-lmi | <upstream>-lmi<ABI>
RELEASE_PATTERN = (
    r"[0-9]+\.[0-9]+\.[0-9]+"
    r"(?:-(?P<abi>[1-9][0-9]*)-stable-lmi|-stable-lmi|-lmi(?P<legacy_abi>[1-9][0-9]*))"
)
_RELEASE_RE = re.compile(RELEASE_PATTERN)
_NOT_SET_RE = re.compile(r"#\s*(CONFIG_[A-Za-z0-9_]+) is not set\s*$")


class LedgerError(ValueError):
    """The ledger (or one of its rows) violates the release contract."""


@dataclass(frozen=True)
class LedgerEntry:
    abi: int
    release: str
    commit: str
    config_sha256: str
    date: str
    status: str
    note: str
    line: int

    @property
    def hash_scheme(self) -> str:
        return hash_scheme_for_abi(self.abi)

    def as_dict(self) -> dict:
        return {
            "abi": str(self.abi),
            "release": self.release,
            "commit": self.commit,
            "config_sha256": self.config_sha256,
            "date": self.date,
            "status": self.status,
            "note": self.note,
            "hash_scheme": self.hash_scheme,
            "line": self.line,
        }


@dataclass(frozen=True)
class Ledger:
    path: Path
    entries: tuple[LedgerEntry, ...]

    @property
    def current(self) -> LedgerEntry:
        return next(entry for entry in self.entries if entry.status == "current")

    @property
    def latest(self) -> LedgerEntry:
        """Highest registered ABI (rows are validated as strictly ascending)."""
        return self.entries[-1]

    def lookup(self, abi: int | str | None = None, *, allow_superseded: bool = False) -> LedgerEntry:
        """Return the requested entry (or the unique current entry)."""
        if abi is None:
            return self.current
        try:
            wanted = int(str(abi).strip())
        except ValueError as exc:  # pragma: no cover - CLI validates first
            raise LedgerError(f"invalid ABI {abi!r}: must be a positive integer") from exc
        entry = next((candidate for candidate in self.entries if candidate.abi == wanted), None)
        if entry is None:
            raise LedgerError(f"ABI {wanted} is not registered in {self.path}")
        if entry.status != "current" and not allow_superseded:
            raise LedgerError(
                f"ABI {entry.abi} ({entry.release}) is '{entry.status}', not current; "
                "pass --allow-superseded to build a historical artifact"
            )
        return entry


@dataclass(frozen=True)
class ConfigVerification:
    """Result of comparing a merged .config with one ledger row."""

    ok: bool
    scheme: str
    raw_sha256: str
    normalized_sha256: str
    entry: LedgerEntry

    @property
    def detail(self) -> str:
        return (
            f"ledger={self.entry.config_sha256} raw={self.raw_sha256} "
            f"normalized={self.normalized_sha256} scheme={self.scheme}"
        )

    def messages(self, config_path: Path) -> list[str]:
        scheme = self.entry.hash_scheme
        if self.ok:
            if self.scheme == "normalized":
                return [f"  [OK] .config SHA256 verified (normalized): {self.normalized_sha256}"]
            if self.scheme == "raw-drift":
                return [
                    f"  [WARN] legacy ABI {self.entry.abi} records a raw .config hash that "
                    "embeds the compiler version;",
                    f"         this toolchain produced {self.raw_sha256} instead. Configuration "
                    "content cannot be verified.",
                    "         Accepted for dry-run only; register the next ABI with "
                    "'kernel_ledger.py hash-config --abi <target-ABI> --abi <target-ABI>' (ABI-01).",
                ]
            if self.scheme == "raw":
                return [
                    f"  [OK] .config SHA256 verified (legacy raw scheme): {self.raw_sha256}",
                    f"  (Notice: ABI {self.entry.abi} predates normalized hashing; "
                    f"ABI {NORMALIZED_HASH_MIN_ABI}+ rows must record 'kernel_ledger.py hash-config --abi <target-ABI> --abi <target-ABI>' output)",
                ]
            return [
                f"  [OK] .config SHA256 verified (legacy row, normalized content match): "
                f"{self.normalized_sha256}",
                f"  (Notice: ABI {self.entry.abi} was registered with the legacy raw hash; the "
                "only difference is build-toolchain identity. Register the next ABI with "
                "'kernel_ledger.py hash-config --abi <target-ABI> --abi <target-ABI>'.)",
            ]
        lines = [
            f"ERROR: .config SHA256 mismatch against kernel-abi.ledger "
            f"(ABI {self.entry.abi}, {scheme} scheme)!",
            f"       Current .config raw SHA256:        {self.raw_sha256}",
            f"       Current .config normalized SHA256: {self.normalized_sha256}",
            f"       Ledger recorded SHA256:            {self.entry.config_sha256}",
        ]
        if scheme == "normalized":
            lines.append(
                "       The normalized hash ignores CONFIG_CC_VERSION_TEXT/GCC_VERSION/"
                "LD_VERSION ... lines;"
            )
            lines.append(
                "       a mismatch therefore means the kernel configuration itself changed."
            )
        else:
            lines.append(
                f"       ABI {self.entry.abi} predates normalized hashing; the raw .config "
                "hash is compiler-version dependent."
            )
        lines.append(
            "       Register a new ABI with 'kernel_ledger.py hash-config --abi <target-ABI> "
            f"{config_path}' or pass --force-ledger-bypass for local debugging."
        )
        return lines


def hash_scheme_for_abi(abi: int) -> str:
    """Return the ``config_hash_scheme`` token recorded for *abi*."""
    return LEDGER_CONFIG_HASH_SCHEME if abi >= NORMALIZED_HASH_MIN_ABI else "raw"


def is_toolchain_probe(key: str, *, abi: int) -> bool:
    """True when *key* only describes the build toolchain, not the payload."""
    if key in TOOLCHAIN_CONFIG_KEYS:
        return True
    if abi < TOOLCHAIN_PREFIX_MIN_ABI:
        return False
    if key.startswith(TOOLCHAIN_CONFIG_PREFIXES):
        return True
    return any(pattern.fullmatch(key) for pattern in TOOLCHAIN_CONFIG_PATTERNS)


def normalize_config_text(text: str, *, abi: int = 40) -> str:
    """Drop build-toolchain identity lines from a merged .config text."""
    # Capability symbols are irrelevant only when no BTF is emitted. Keep them
    # in BTF-enabled builds: tool capabilities can then alter the actual payload.
    ignored: set[str] = set()
    if abi >= 40 and 'CONFIG_DEBUG_INFO_BTF=y' not in text.splitlines():
        ignored.update(re.findall(r'\bCONFIG_PAHOLE_HAS_[A-Za-z0-9_]+', text))
    kept: list[str] = []
    for line in text.splitlines():
        not_set = _NOT_SET_RE.match(line)
        key = not_set.group(1) if not_set else line.split("=", 1)[0].strip()
        if key in ignored or is_toolchain_probe(key, abi=abi):
            continue
        kept.append(line)
    return "\n".join(kept) + ("\n" if kept else "")


def config_sha256(path: str | Path, *, raw: bool = False, abi: int = 40) -> str:
    """Return the ledger config hash for *path* (normalized unless ``raw``)."""
    return config_bytes_sha256(Path(path).read_bytes(), raw=raw, abi=abi)


def config_bytes_sha256(data: bytes, *, raw: bool = False, abi: int = 40) -> str:
    """Hash an extracted config using the same policy as file-based callers."""
    if raw:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha256(normalize_config_text(data.decode("utf-8"), abi=abi).encode("utf-8")).hexdigest()


def parse_ledger(path: str | Path) -> Ledger:
    """Parse and fully validate a ledger file.

    Raises ``OSError`` when the file cannot be read and ``LedgerError`` when a
    row violates the contract.  Callers that only need to select a row should
    use :meth:`Ledger.lookup`.
    """
    ledger_path = Path(path)
    content = ledger_path.read_text(encoding="utf-8")

    entries: list[LedgerEntry] = []
    seen_abi: dict[int, int] = {}
    previous_abi = 0

    for line_number, raw_line in enumerate(content.splitlines(), 1):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        fields = [field.strip() for field in raw_line.split("|")]
        if len(fields) != 7:
            raise LedgerError(
                f"line {line_number}: malformed record "
                f"(expected 7 fields, got {len(fields)})"
            )
        abi_text, release, commit, digest, date, status, note = fields

        if not _ABI_RE.fullmatch(abi_text):
            raise LedgerError(
                f"line {line_number}: invalid ABI '{abi_text}' (must be a positive integer)"
            )
        abi = int(abi_text)
        if abi in seen_abi:
            raise LedgerError(
                f"line {line_number}: duplicate ABI {abi} (first seen on line {seen_abi[abi]})"
            )
        seen_abi[abi] = line_number
        if abi <= previous_abi:
            raise LedgerError(
                f"line {line_number}: ABI {abi} is not greater than the previous row "
                f"(ABI {previous_abi}); rows must be strictly ascending"
            )
        previous_abi = abi

        release_match = _RELEASE_RE.fullmatch(release)
        if release_match is None:
            raise LedgerError(
                f"line {line_number}: invalid release '{release}' "
                "(expected X.Y.Z-<ABI>-stable-lmi; pre-cutover rows may use "
                "X.Y.Z-lmi<ABI> or X.Y.Z-stable-lmi)"
            )
        abi_in_name = release_match.group("abi")
        if abi_in_name is not None:
            if int(abi_in_name) != abi:
                raise LedgerError(
                    f"line {line_number}: release '{release}' does not match ABI {abi} "
                    f"(the ABI in the release name is {abi_in_name})"
                )
        else:
            if abi >= ABI_IN_RELEASE_MIN_ABI:
                raise LedgerError(
                    f"line {line_number}: release '{release}' omits the ABI; ABI "
                    f"{ABI_IN_RELEASE_MIN_ABI} and later must be named "
                    f"X.Y.Z-{abi}-stable-lmi so each build owns its own "
                    "/lib/modules directory and package version"
                )
            legacy_abi = release_match.group("legacy_abi")
            if legacy_abi is not None and int(legacy_abi) != abi:
                raise LedgerError(
                    f"line {line_number}: release '{release}' does not match ABI {abi}"
                )

        if not _COMMIT_RE.fullmatch(commit):
            raise LedgerError(
                f"line {line_number}: invalid commit '{commit}' "
                "(must be 12-40 lowercase hex characters)"
            )
        if status not in STATUSES:
            raise LedgerError(
                f"line {line_number}: invalid status '{status}' "
                "(must be 'current' or 'superseded')"
            )
        if status == "current" and len(commit) != 40:
            raise LedgerError(
                f"line {line_number}: current ABI commit must be the full 40 hex characters "
                f"(got {len(commit)})"
            )

        if not _HASH_RE.fullmatch(digest):
            raise LedgerError(
                f"line {line_number}: invalid config SHA256 '{digest[:16]}...' "
                "(must be 64 lowercase hex characters)"
            )
        if not _DATE_RE.fullmatch(date):
            raise LedgerError(
                f"line {line_number}: invalid date '{date}' (expected YYYY-MM-DD)"
            )

        entries.append(
            LedgerEntry(
                abi=abi,
                release=release,
                commit=commit,
                config_sha256=digest,
                date=date,
                status=status,
                note=note,
                line=line_number,
            )
        )

    if not entries:
        raise LedgerError(f"{ledger_path}: ledger contains no ABI records")
    current = [entry for entry in entries if entry.status == "current"]
    if len(current) != 1:
        raise LedgerError(
            f"{ledger_path}: ledger must contain exactly one 'current' ABI "
            f"(found {len(current)})"
        )
    return Ledger(path=ledger_path, entries=tuple(entries))


def verify_config(
    entry: LedgerEntry,
    config_path: str | Path,
    allow_legacy_drift: bool = False,
) -> ConfigVerification:
    """Compare a merged .config with the hash recorded for *entry*.

    Legacy rows (ABI < NORMALIZED_HASH_MIN_ABI) stored the raw .config hash,
    which embeds CONFIG_CC_VERSION_TEXT and therefore cannot be reproduced on a
    different toolchain (ABI-01).  *allow_legacy_drift* lets a dry-run report
    that situation instead of failing; real builds and packaging keep the
    strict comparison until the next ABI is registered with the normalized
    scheme.
    """
    raw = config_sha256(config_path, raw=True)
    normalized = config_sha256(config_path, abi=entry.abi)
    if entry.abi >= NORMALIZED_HASH_MIN_ABI:
        if normalized == entry.config_sha256:
            return ConfigVerification(True, "normalized", raw, normalized, entry)
        return ConfigVerification(False, "normalized", raw, normalized, entry)
    if raw == entry.config_sha256:
        return ConfigVerification(True, "raw", raw, normalized, entry)
    if normalized == entry.config_sha256:
        # Transitional window: the row was computed on the same configuration
        # with a different compiler build.  Accept, but say so loudly.
        return ConfigVerification(True, "raw-normalized", raw, normalized, entry)
    if allow_legacy_drift:
        return ConfigVerification(True, "raw-drift", raw, normalized, entry)
    return ConfigVerification(False, "raw", raw, normalized, entry)


def _entry_value(entry: LedgerEntry, field: str) -> str:
    try:
        value = entry.as_dict()[field]
    except KeyError:
        raise LedgerError(
            f"unknown field '{field}' (choose from: "
            + ", ".join(sorted(entry.as_dict()))
            + ")"
        ) from None
    return str(value)


def _cmd_show(args: argparse.Namespace) -> int:
    ledger = parse_ledger(args.ledger)
    if args.latest:
        entry = ledger.latest
    else:
        entry = ledger.lookup(args.abi, allow_superseded=args.allow_superseded)
    if args.format == "value" or args.field:
        print(_entry_value(entry, args.field or "release"))
        return 0
    if args.format == "json":
        print(json.dumps(entry.as_dict(), ensure_ascii=False, sort_keys=True))
        return 0
    for name, value in entry.as_dict().items():
        if name == "line":
            continue
        print(f"LEDGER_{name.upper()}={shlex.quote(str(value))}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    ledger = parse_ledger(args.ledger)
    current = ledger.current
    print(f"== kernel-abi.ledger: {ledger.path}")
    print(f"   records: {len(ledger.entries)} (1 current)")
    print(f"   current: ABI {current.abi}  {current.release}  {current.commit[:12]}")
    print(f"   config hash scheme: {current.hash_scheme}")
    print("  [OK] ledger structure, ABI ordering and current entry validated")
    return 0


def _cmd_hash_config(args: argparse.Namespace) -> int:
    print(config_sha256(args.config, raw=args.raw, abi=args.abi))
    return 0


def _cmd_hash_scheme(args: argparse.Namespace) -> int:
    print(hash_scheme_for_abi(args.abi))
    return 0


def _cmd_releases(args: argparse.Namespace) -> int:
    """Print every registered KERNELRELEASE, one per line.

    Packaging derives the cross-ABI ``Conflicts`` list from this instead of
    re-splitting the ledger by hand, so a malformed row can never turn into a
    bogus package name.
    """
    for entry in parse_ledger(args.ledger).entries:
        print(entry.release)
    return 0


def _cmd_verify_config(args: argparse.Namespace) -> int:
    ledger = parse_ledger(args.ledger)
    entry = ledger.lookup(args.abi, allow_superseded=args.allow_superseded)
    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"ERROR: {config_path} does not exist for SHA256 validation", file=sys.stderr)
        return 1
    result = verify_config(entry, config_path, allow_legacy_drift=args.allow_legacy_drift)
    if result.ok:
        if not args.quiet:
            for line in result.messages(config_path):
                print(line)
            print(f"  (ABI {entry.abi}: {entry.release})")
        return 0
    lines = result.messages(config_path)
    if args.bypass:
        for line in lines:
            print(line, file=sys.stderr)
        print(
            "WARNING: .config SHA256 check bypassed via --force-ledger-bypass",
            file=sys.stderr,
        )
        return 0
    for line in lines:
        print(line, file=sys.stderr)
    print(
        "FATAL: Unregistered kernel configuration. Only verified configurations "
        "registered in configs/kernel-abi.ledger may be built/packaged.",
        file=sys.stderr,
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Parse, validate and query configs/kernel-abi.ledger.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    show = subparsers.add_parser("show", help="print the selected ledger entry")
    show.add_argument("--ledger", required=True)
    show.add_argument("--abi", help="ABI number (default: the unique current row)")
    show.add_argument(
        "--latest",
        action="store_true",
        help="select the highest registered ABI (normally the current row)",
    )
    show.add_argument(
        "--allow-superseded",
        action="store_true",
        help="permit selecting a historical (superseded) ABI",
    )
    show.add_argument("--format", choices=("shell", "json", "value"), default="shell")
    show.add_argument("--field", help="single field to print (implies --format value)")
    show.set_defaults(func=_cmd_show)

    check = subparsers.add_parser("check", help="validate a ledger file")
    check.add_argument("--ledger", required=True)
    check.set_defaults(func=_cmd_check)

    hash_config = subparsers.add_parser("hash-config", help="print the ledger config hash")
    hash_config.add_argument("config")
    hash_config.add_argument("--abi", type=int, required=True, help="target ABI (required; historical ABIs retain their original normalization)")
    hash_config.add_argument("--raw", action="store_true", help="legacy raw hash")
    hash_config.set_defaults(func=_cmd_hash_config)

    hash_scheme = subparsers.add_parser(
        "hash-scheme", help="print the config_hash_scheme token for an ABI"
    )
    hash_scheme.add_argument(
        "--abi",
        type=int,
        default=TOOLCHAIN_PREFIX_MIN_ABI,
        help=f"target ABI (default: {TOOLCHAIN_PREFIX_MIN_ABI})",
    )
    hash_scheme.set_defaults(func=_cmd_hash_scheme)

    releases = subparsers.add_parser(
        "releases", help="print every registered KERNELRELEASE (one per line)"
    )
    releases.add_argument("--ledger", required=True)
    releases.set_defaults(func=_cmd_releases)

    verify = subparsers.add_parser("verify-config", help="verify a merged .config")
    verify.add_argument("--ledger", required=True)
    verify.add_argument("--config", required=True)
    verify.add_argument("--abi", help="ABI number (default: the unique current row)")
    verify.add_argument("--allow-superseded", action="store_true")
    verify.add_argument(
        "--bypass",
        action="store_true",
        help="downgrade a mismatch to a warning (debug builds only)",
    )
    verify.add_argument("--quiet", action="store_true", help="only print on mismatch")
    verify.add_argument(
        "--allow-legacy-drift",
        action="store_true",
        help="accept a legacy (ABI<38) raw-hash mismatch; dry-run only (the raw hash is "
        "compiler-version dependent)",
    )
    verify.set_defaults(func=_cmd_verify_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (OSError, UnicodeDecodeError, LedgerError) as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
