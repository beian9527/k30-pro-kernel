#!/usr/bin/env bash
# Build the lmi kernel (Xiaomi Redmi K30 Pro / POCO F2 Pro, SM8250).
#
# Single source of truth for the build procedure, strictly coupled with
# configs/kernel-abi.ledger per android-mainline-port (references/ubuntu.md §3
# and AGENTS.md §4).
#
# Usage:
#   lmi/scripts/build-kernel.sh [options]
#
# Options:
#   -O <dir>                 build output directory        (default: out/)
#   -f <dir>                 EXTRA_FIRMWARE_DIR override for fragments that set
#                            CONFIG_EXTRA_FIRMWARE (the registered config embeds
#                            no firmware, so this is a debug/custom-build knob)
#   -c <frag>                extra config fragment(s) merged on top of
#                            lmi/scripts/*.config; may be given multiple times
#   -j <n>                   parallel jobs                 (default: nproc)
#   -a, --abi <n>            target ABI from ledger        (default: current)
#   --ledger <path>          override kernel-abi.ledger path
#   --force-ledger-bypass    bypass git commit and .config sha256 assertion (debug only)
#   --check-ledger           validate git commit & .config against ledger and exit
#   --dry-run                validate in a temporary build directory;
#                            write .config to -O only if no build is complete
#   --ccache                 prefix the compiler with ccache
#   -h, --help               display this help and exit
#
# Environment:
#   CROSS_COMPILE  toolchain prefix (default: aarch64-linux-gnu-)
#   ARCH           forced to arm64
#
# The build dynamically links to kernel-abi.ledger: the ledger release is split into the
# upstream version and the LOCALVERSION suffix (e.g. "-61-stable-lmi"), the resulting
# KERNELRELEASE is asserted against the ledger, and the git commit and merged .config
# sha256 are verified.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# Verify required commands are available
for cmd in git python3 sha256sum awk sed flock; do
	command -v "$cmd" >/dev/null 2>&1 || {
		echo "FATAL: required command not found: $cmd" >&2
		exit 1
	}
done

source "$REPO_ROOT/lmi/scripts/source-state.sh"
ARCH=arm64
CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"

# Build-host tools that Kbuild invokes directly.  dtc is built in-tree, so it is
# deliberately not required from the host.
for cmd in make bc flex bison "${CROSS_COMPILE}gcc"; do
	command -v "$cmd" >/dev/null 2>&1 || {
		echo "FATAL: required build command not found: $cmd" >&2
		exit 1
	}
done

OUT_DIR="${REPO_ROOT}/out"
FW_DIR=""
JOBS="$(nproc 2>/dev/null || echo 1)"
EXTRA_FRAGS=()
USE_CCACHE=0
TARGET_ABI=""
BYPASS_LEDGER=0
CHECK_LEDGER_ONLY=0
DRY_RUN=0

# Locate kernel-abi.ledger (shared helper in source-state.sh).
LEDGER_FILE="$(lmi_locate_ledger "$REPO_ROOT" "${LEDGER_FILE:-}")" || LEDGER_FILE=""

usage() {
	cat <<EOF
Usage: $0 [options]

Options:
  -O <dir>                 Build output directory (default: out/)
  -f <dir>                 EXTRA_FIRMWARE_DIR override for fragments that set
                           CONFIG_EXTRA_FIRMWARE (no effect when the list is empty)
  -c <frag>                Extra config fragment(s); may be given multiple times
  -j <n>                   Parallel build jobs (default: nproc)
  -a, --abi <num>          Target ABI number from kernel-abi.ledger (default: current)
  --ledger <path>          Path to kernel-abi.ledger
  --force-ledger-bypass    Bypass git commit and .config sha256 assertion (debug only)
  --bypass-ledger          Alias for --force-ledger-bypass
  --check-ledger           Validate git commit and .config sha256 against ledger and exit
  --dry-run                Perform config generation, ledger checks, assertions, skip make
  --ccache                 Prefix compiler with ccache
  -h, --help               Show this help message and exit

Environment:
  CROSS_COMPILE            Cross compiler prefix (default: aarch64-linux-gnu-)
  ARCH                     Target architecture (forced to arm64)
EOF
}

while [ $# -gt 0 ]; do
	case "$1" in
	-O)
		[ $# -ge 2 ] || { echo "ERROR: -O requires an argument" >&2; exit 2; }
		OUT_DIR="$2"; shift 2 ;;
	-f)
		[ $# -ge 2 ] || { echo "ERROR: -f requires an argument" >&2; exit 2; }
		FW_DIR="$2"; shift 2 ;;
	-c)
		[ $# -ge 2 ] || { echo "ERROR: -c requires an argument" >&2; exit 2; }
		EXTRA_FRAGS+=("$2"); shift 2 ;;
	-j)
		[ $# -ge 2 ] || { echo "ERROR: -j requires an argument" >&2; exit 2; }
		[[ "$2" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: -j requires a positive integer (>= 1)" >&2; exit 2; }
		JOBS="$2"; shift 2 ;;
	-j*)
		JOBS="${1#-j}"
		[[ "$JOBS" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: -j requires a positive integer (>= 1)" >&2; exit 2; }
		shift ;;
	-a|--abi)
		[ $# -ge 2 ] || { echo "ERROR: --abi requires an argument" >&2; exit 2; }
		[[ "$2" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --abi requires a positive integer (>= 1)" >&2; exit 2; }
		TARGET_ABI="$2"; shift 2 ;;
	--abi=*)
		TARGET_ABI="${1#*=}"
		[[ "$TARGET_ABI" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --abi requires a positive integer (>= 1)" >&2; exit 2; }
		shift ;;
	--ledger)
		[ $# -ge 2 ] || { echo "ERROR: --ledger requires an argument" >&2; exit 2; }
		LEDGER_FILE="$2"; shift 2 ;;
	--ledger=*) LEDGER_FILE="${1#*=}"; shift ;;
	--force-ledger-bypass|--bypass-ledger) BYPASS_LEDGER=1; shift ;;
	--check-ledger) CHECK_LEDGER_ONLY=1; shift ;;
	--dry-run) DRY_RUN=1; shift ;;
	--ccache) USE_CCACHE=1; shift ;;
	-h|--help)
		usage
		exit 0
		;;
	*) echo "unknown option: $1" >&2; exit 2 ;;
	esac
done

if [ "$BYPASS_LEDGER" -eq 1 ]; then
    echo "WARNING: --force-ledger-bypass is enabled; this is an unverified debug operation" >&2
fi

# --ledger is resolved against the caller's cwd before the script changes
# directory; CI passes it relative to the integration workspace.
if [ -n "$LEDGER_FILE" ]; then
	LEDGER_FILE="$(realpath -m -- "$LEDGER_FILE")"
fi

lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER"
INITIAL_SOURCE_COMMIT="$LMI_SOURCE_COMMIT"

LEDGER_CLI=(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py")
LEDGER_SNAPSHOT=""
DRY_RUN_OUT=""
trap 'rm -f -- "$LEDGER_SNAPSHOT"; rm -rf -- "$DRY_RUN_OUT"' EXIT

# Resolve ABI and expected KERNELRELEASE from the ledger through the single
# canonical parser (lmi/scripts/kernel_ledger.py).  That parser owns field
# validation, ABI ordering, commit shape and the "exactly one current row"
# rule, so build, packaging and CI can never disagree about ledger validity.
# A missing ledger is the only reason to fall back to the bypass path: an
# explicit --ledger that does not exist is *also* a missing ledger, so
# --force-ledger-bypass must still win there instead of failing the run.
if [ $BYPASS_LEDGER -eq 1 ] && { [ -z "$LEDGER_FILE" ] || [ ! -f "$LEDGER_FILE" ]; }; then
	if [ -n "$LEDGER_FILE" ]; then
		echo "== WARNING: Bypassing kernel-abi.ledger (${LEDGER_FILE} not found) =="
	else
		echo "== WARNING: Bypassing kernel-abi.ledger (ledger file not found) =="
	fi
	if [ -z "$TARGET_ABI" ]; then
		echo "FATAL: --force-ledger-bypass without a ledger requires an explicit --abi <n>" >&2
		echo "       There is no current row to inherit the ABI from; a silent default" >&2
		echo "       would produce a mislabelled kernel release and module directory." >&2
		exit 1
	fi
	CURRENT_ABI="$TARGET_ABI"
	# No ledger row to name the build: derive the upstream version from the tree
	# itself so a debug build still gets a self-describing release name.
	_BYPASS_UPSTREAM="$(make -s -C "$REPO_ROOT" kernelversion 2>/dev/null || echo 7.3.3)"
	EXPECTED_KERNELRELEASE="${_BYPASS_UPSTREAM}-${CURRENT_ABI}-stable-lmi"
	LEDGER_COMMIT=""
	LEDGER_CONFIG_HASH=""
	LEDGER_STATUS="bypassed"
	LEDGER_HASH_SCHEME="bypassed"
else
	if [ -z "$LEDGER_FILE" ] || [ ! -f "$LEDGER_FILE" ]; then
		echo "FATAL: configs/kernel-abi.ledger not found" >&2
		echo "       According to AGENTS.md §4 and references/ubuntu.md §3, all kernel builds must track kernel-abi.ledger." >&2
		exit 1
	fi
	lmi_snapshot_ledger "$LEDGER_FILE"
	SHOW_ARGS=(show --ledger "$LEDGER_SNAPSHOT")
	if [ -n "$TARGET_ABI" ]; then
		SHOW_ARGS+=(--abi "$TARGET_ABI" --allow-superseded)
	fi
	LEDGER_ENV="$("${LEDGER_CLI[@]}" "${SHOW_ARGS[@]}")" || {
		echo "FATAL: cannot select ABI from ${LEDGER_FILE}" >&2
		exit 1
	}
	eval "$LEDGER_ENV"
	# The parser prints the ledger field names; keep the historical shell
	# variable names used throughout this script.
	LEDGER_CONFIG_HASH="$LEDGER_CONFIG_SHA256"
	CURRENT_ABI="$LEDGER_ABI"
	EXPECTED_KERNELRELEASE="$LEDGER_RELEASE"
	echo "== Loaded Kernel ABI ${CURRENT_ABI} from ledger =="
	echo "   Status:           ${LEDGER_STATUS}"
	echo "   Expected release: ${EXPECTED_KERNELRELEASE}"
	echo "   Ledger commit:    ${LEDGER_COMMIT}"
	echo "   Ledger .config:   ${LEDGER_CONFIG_HASH} (${LEDGER_HASH_SCHEME} scheme)"
fi

cd "$REPO_ROOT"

# kbuild resolves INSTALL_MOD_PATH relative to the output directory, so a
# relative -O would install modules into <OUT>/<OUT>/lib/modules and
# package-deb.sh would then reject the build as "modular kernel requires
# installed modules".  Normalise to an absolute path against the repo root,
# which is also the directory the rest of this script treats as the base.
# This happens before --check-ledger so a relative -O works from any cwd.
case "$OUT_DIR" in
/*) ;;
*) OUT_DIR="$REPO_ROOT/$OUT_DIR" ;;
esac
OUT_DIR="$(realpath -m -- "$OUT_DIR")"

# Function to validate Git commit
validate_git_commit() {
	if [ -n "${LEDGER_COMMIT:-}" ]; then
		local cur_commit ledger_commit
		cur_commit="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
		if ! ledger_commit="$(lmi_resolve_commit "$REPO_ROOT" "$LEDGER_COMMIT")"; then
			lmi_source_state_error "$BYPASS_LEDGER" \
				"ledger commit '$LEDGER_COMMIT' does not resolve to a unique commit" || exit 1
		elif [ -z "$cur_commit" ]; then
			echo "FATAL: cannot verify kernel source commit against kernel-abi.ledger" >&2
			[ $BYPASS_LEDGER -eq 1 ] || exit 1
		else
			if [ "$cur_commit" != "$ledger_commit" ]; then
				echo "ERROR: Git commit mismatch against kernel-abi.ledger (ABI ${CURRENT_ABI})!" >&2
				echo "       Current repo commit: ${cur_commit:0:12} (${cur_commit})" >&2
				echo "       Ledger recorded:     ${LEDGER_COMMIT}" >&2
				if [ $BYPASS_LEDGER -eq 1 ]; then
					echo "WARNING: Git commit check bypassed via --force-ledger-bypass" >&2
				else
					echo "FATAL: Unregistered Git commit. Only verified commits registered in kernel-abi.ledger may be built." >&2
					echo "       (Pass --force-ledger-bypass to override for local debugging)" >&2
					exit 1
				fi
			else
				echo "  [OK] Git commit verified: ${LEDGER_COMMIT}"
			fi
		fi
	fi
}

# Function to validate .config SHA256 against the selected ledger row.
# The shared parser implements the normalized-hash scheme and the legacy
# raw-hash transition policy (see lmi/scripts/kernel_ledger.py).
validate_config_sha256() {
	if [ -n "${LEDGER_CONFIG_HASH:-}" ]; then
		if [ ! -f "$OUT_DIR/.config" ]; then
			echo "ERROR: $OUT_DIR/.config does not exist for SHA256 validation" >&2
			return 1
		fi
		local -a args=(verify-config --ledger "$LEDGER_SNAPSHOT"
			--config "$OUT_DIR/.config")
		if [ -n "${TARGET_ABI:-}" ]; then
			args+=(--abi "$TARGET_ABI" --allow-superseded)
		fi
		if [ $BYPASS_LEDGER -eq 1 ]; then
			args+=(--bypass)
		fi
		"${LEDGER_CLI[@]}" "${args[@]}"
	fi
}

# Ledger check only mode
if [ $CHECK_LEDGER_ONLY -eq 1 ]; then
	echo "== Ledger Validation Mode (ABI ${CURRENT_ABI}) =="
	# Use the same lock as building and packaging before inspecting output.
	if [ ! -d "$OUT_DIR" ]; then
		echo "FATAL: build output directory does not exist: $OUT_DIR" >&2
		exit 1
	fi
	exec 9>"$OUT_DIR/.build.lock"
	if ! flock -n 9; then
		echo "FATAL: another build or packaging run is already using $OUT_DIR" >&2
		exit 1
	fi
	validate_git_commit
	if [ -s "$OUT_DIR/.config" ]; then
		validate_config_sha256
	elif [ -n "${LEDGER_CONFIG_HASH:-}" ] && [ $BYPASS_LEDGER -eq 0 ]; then
		echo "FATAL: $OUT_DIR/.config missing or empty; cannot validate ABI config hash" >&2
		exit 1
	else
		echo "  (Notice: no ledger config hash to validate)"
	fi
	# A ledger check without a compiled release cannot prove that the config
	# actually produced the registered KERNELRELEASE; fail closed instead of
	# silently skipping the release assertion (BLD-21).
	if [ ! -s "$OUT_DIR/include/config/kernel.release" ]; then
		echo "FATAL: $OUT_DIR/include/config/kernel.release missing or empty" >&2
		echo "       --check-ledger validates a completed build; run build-kernel.sh first." >&2
		exit 1
	fi
	ACTUAL_RELEASE="$(<"$OUT_DIR/include/config/kernel.release")"
	if [ "$ACTUAL_RELEASE" != "$EXPECTED_KERNELRELEASE" ]; then
		echo "ERROR: kernel.release is '$ACTUAL_RELEASE', expected '$EXPECTED_KERNELRELEASE'" >&2
		echo "       A bare 'make O=$OUT_DIR' rewrites this file without LOCALVERSION=." >&2
		exit 1
	fi
	echo "  kernel.release: $ACTUAL_RELEASE"
	# Even a debug ledger check must describe a completed, unchanged payload.
	lmi_check_build_complete "$REPO_ROOT" "$OUT_DIR" "$ACTUAL_RELEASE" "$BYPASS_LEDGER" 1
	lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER" "$INITIAL_SOURCE_COMMIT"
	echo "== Ledger validation check passed =="
	exit 0
fi

MAKE_ARGS=(ARCH="$ARCH" CROSS_COMPILE="$CROSS_COMPILE" -j"$JOBS")
if [ "$USE_CCACHE" -eq 1 ]; then
	MAKE_ARGS+=(CC="ccache ${CROSS_COMPILE}gcc")
fi

# Reproducible build identity: derive from the commit, not the wall clock.
export KBUILD_BUILD_USER="${KBUILD_BUILD_USER:-k30}"
export KBUILD_BUILD_HOST="${KBUILD_BUILD_HOST:-k30-build}"
export KBUILD_BUILD_VERSION="${KBUILD_BUILD_VERSION:-1}"
if [ -z "${KBUILD_BUILD_TIMESTAMP:-}" ]; then
	KBUILD_BUILD_TIMESTAMP="$(git -C "$REPO_ROOT" log -1 --format=%cI)"
	export KBUILD_BUILD_TIMESTAMP
fi

# Early git commit check
validate_git_commit

echo "== lmi kernel build =="
echo "  output:    $OUT_DIR"
echo "  toolchain: $CROSS_COMPILE (ccache: $USE_CCACHE)"

mkdir -p "$OUT_DIR"

# Fail closed on an output directory inside the source tree that Git does not
# ignore: a build drops tens of thousands of untracked objects there, and
# source-state.sh would then reject the tree as dirty for a build that changed
# no source file.  Directories outside the repository cannot pollute it (docs
# document -O /tmp/... for out-of-tree builds), so they are exempt.
if [ "${OUT_DIR#"$REPO_ROOT"/}" != "$OUT_DIR" ]; then
	git -C "$REPO_ROOT" check-ignore -q -- "$OUT_DIR" || {
		echo "FATAL: OUT_DIR $OUT_DIR is not git-ignored" >&2
		echo "       A build would leave untracked objects in the source tree and" >&2
		echo "       source-state.sh would reject it as dirty.  Add the path to" >&2
		echo "       .gitignore (or build outside the repository with -O)." >&2
		exit 1
	}
fi

# One build per output directory.  Without this, two concurrent invocations
# can interleave .config generation and object compilation, and a failed
# build can leave a mix of old and new artifacts behind.
exec 9>"$OUT_DIR/.build.lock"
if ! flock -n 9; then
	echo "FATAL: another kernel build is already using $OUT_DIR" >&2
	echo "       Wait for it to finish, or use a separate -O directory." >&2
	exit 1
fi

# Refuse to reuse a directory that was populated for a different architecture.
if [ -f "$OUT_DIR/.build-arch" ]; then
	PREV_ARCH="$(cat "$OUT_DIR/.build-arch")"
	if [ "$PREV_ARCH" != "$ARCH" ]; then
		echo "FATAL: $OUT_DIR was last used for '$PREV_ARCH', not '$ARCH'" >&2
		echo "       Remove it or use a fresh -O directory." >&2
		exit 1
	fi
fi
if [ "$DRY_RUN" -eq 1 ]; then
	REQUESTED_OUT="$OUT_DIR"
	DRY_RUN_OUT="$(mktemp -d "$REQUESTED_OUT/.lmi-dry-run.XXXXXX")"
	OUT_DIR="$DRY_RUN_OUT"
else
	# Invalidate the previous build before Kconfig can change its inputs.
	rm -f "$OUT_DIR/.build-complete"
	echo "$ARCH" > "$OUT_DIR/.build-arch"
fi

echo "== defconfig =="
make O="$OUT_DIR" ARCH="$ARCH" CROSS_COMPILE="$CROSS_COMPILE" defconfig

echo "== merge lmi config fragments =="
# -m: merge into $OUT_DIR/.config without running olddefconfig yet
# The fragments live in exactly one place: lmi/scripts/.  arch/arm64/configs
# only carries the upstream defconfig; a second copy there silently went stale
# once already and must not come back.
FRAGS=("$REPO_ROOT/lmi/scripts/sm8250-server.config" "$REPO_ROOT/lmi/scripts/sm8250-xiaomi-lmi.config" "${EXTRA_FRAGS[@]}")
# merge_config.sh splits its input list.  Give it only relative, numbered
# names, including when the source or output directory itself has spaces.
(
	MERGE_DIR="$(mktemp -d "$OUT_DIR/.lmi-merge.XXXXXX")"
	trap 'rm -rf "$MERGE_DIR"' EXIT
	cp -- "$OUT_DIR/.config" "$MERGE_DIR/.config"
	MERGE_FRAGS=()
	for i in "${!FRAGS[@]}"; do
		cp -- "${FRAGS[$i]}" "$MERGE_DIR/$i.config"
		MERGE_FRAGS+=("$i.config")
	done
	cd "$MERGE_DIR"
	KCONFIG_CONFIG=.config bash "$REPO_ROOT/scripts/kconfig/merge_config.sh" \
		-m .config "${MERGE_FRAGS[@]}"
	cp -- .config "$OUT_DIR/.config"
)

# Point EXTRA_FIRMWARE at the caller-provided staging directory.
#
# Kconfig only keeps CONFIG_EXTRA_FIRMWARE_DIR when CONFIG_EXTRA_FIRMWARE is
# non-empty (the symbol depends on it), so this is a path override for custom
# fragments that request firmware blobs; the registered config embeds none.
# The value is written with Python instead of sed so quotes/backslashes in the
# path cannot produce a truncated or unparsable string.
if [ -n "$FW_DIR" ]; then
	# Kconfig strings do not support JSON control-character escapes.  Check
	# before command substitution can strip trailing newlines, including in
	# a symlink target resolved by realpath.
	FW_DIR="$(python3 - "$REPO_ROOT" "$FW_DIR" <<'PY'
import os
import sys

paths = (sys.argv[2], os.path.realpath(os.path.join(sys.argv[1], sys.argv[2])))
if any(ord(c) < 32 or 127 <= ord(c) <= 159 for path in paths for c in path):
    sys.exit("FATAL: firmware directory contains unsupported control characters")
print(paths[1])
PY
)"
	if [ ! -d "$FW_DIR" ]; then
		echo "firmware dir not found: $FW_DIR" >&2
		exit 1
	fi
	python3 - "$OUT_DIR/.config" "$FW_DIR" <<'PY'
import json
import sys
from pathlib import Path

config, firmware_dir = Path(sys.argv[1]), sys.argv[2]
setting = "CONFIG_EXTRA_FIRMWARE_DIR=" + json.dumps(firmware_dir, ensure_ascii=False)
lines, replaced = [], False
for line in config.read_text(encoding="utf-8").splitlines():
    if line.startswith("CONFIG_EXTRA_FIRMWARE_DIR="):
        if not replaced:
            lines.append(setting)
            replaced = True
        continue
    lines.append(line)
if not replaced:
    lines.append(setting)
config.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
fi

# Dynamically set LOCALVERSION to match release suffix
if [[ "$EXPECTED_KERNELRELEASE" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-.+)$ ]]; then
	LOCALVERSION_SUFFIX="${BASH_REMATCH[1]}"
else
	LOCALVERSION_SUFFIX="-${CURRENT_ABI}-stable-lmi"
fi
sed -i -e "s|^CONFIG_LOCALVERSION=.*|CONFIG_LOCALVERSION=\"${LOCALVERSION_SUFFIX}\"|" "$OUT_DIR/.config"

echo "== olddefconfig =="
KCONFIG_WARN_UNKNOWN_SYMBOLS=1 KCONFIG_WERROR=1 \
    make O="$OUT_DIR" ARCH="$ARCH" CROSS_COMPILE="$CROSS_COMPILE" olddefconfig

CONFIG_ASSERT_ARGS=("$OUT_DIR/.config" "${FRAGS[@]}" "--localversion=$LOCALVERSION_SUFFIX"
	"--kconfig-root=$REPO_ROOT")
if [ -n "$FW_DIR" ]; then
	CONFIG_ASSERT_ARGS+=("--firmware-dir=$FW_DIR")
fi
python3 "$REPO_ROOT/lmi/scripts/assert-fragments.py" "${CONFIG_ASSERT_ARGS[@]}"

if [ -n "$FW_DIR" ] && ! grep -q '^CONFIG_EXTRA_FIRMWARE=".\+"' "$OUT_DIR/.config"; then
	echo "NOTE: -f/--firmware-dir has no effect: CONFIG_EXTRA_FIRMWARE is empty," >&2
	echo "      so Kconfig drops CONFIG_EXTRA_FIRMWARE_DIR. Request firmware blobs" >&2
	echo "      in a config fragment (CONFIG_EXTRA_FIRMWARE=\"...\") to embed them." >&2
fi

echo "== Option B: Modular kernel support (TD-08 / DR-26) =="
# 允许配置中的 =m 模块编译，并将核心服务强制断言为 =y
for sym in ZRAM ZRAM_BACKEND_ZSTD NF_TABLES IPV6 BRIDGE VETH OVERLAY_FS; do
	grep -q "^CONFIG_${sym}=y" "$OUT_DIR/.config" || {
		echo "FATAL: CONFIG_${sym} is not builtin" >&2
		exit 1
	}
done

# Hard gate, carried from the legacy build: olddefconfig must not have
# undone the command-line policy.  CMDLINE_FORCE would eat U-Boot's
# root= and panic at boot.
if grep -q "^CONFIG_CMDLINE_FORCE=y" "$OUT_DIR/.config"; then
	echo "FATAL: CONFIG_CMDLINE_FORCE=y after olddefconfig" >&2
	exit 1
fi
if ! grep -q "^CONFIG_CMDLINE_FROM_BOOTLOADER=y" "$OUT_DIR/.config"; then
	echo "FATAL: CONFIG_CMDLINE_FROM_BOOTLOADER is not set" >&2
	exit 1
fi
if ! grep -q "^CONFIG_LOCALVERSION=\"${LOCALVERSION_SUFFIX}\"" "$OUT_DIR/.config"; then
	echo "FATAL: CONFIG_LOCALVERSION drifted (expected ${LOCALVERSION_SUFFIX})" >&2
	exit 1
fi

# Validate merged .config SHA256 against ledger
validate_config_sha256

# Fail early (before a 15+ minute build) if any requested firmware file is
# missing from the staging directory.  Kbuild splits CONFIG_EXTRA_FIRMWARE on
# whitespace (firmware names cannot contain spaces), so use the same rule
# instead of turning each character into a line.
python3 - "$OUT_DIR/.config" "$REPO_ROOT" <<'PYFW'
from pathlib import Path
import re
import sys

# Match conf_set_sym_val(S_STRING): remove each backslash escaping the
# following character. Do not interpret Python/JSON control escapes.
def kconfig_string(symbol):
    for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
        if line.startswith(symbol + "="):
            value = line.split("=", 1)[1]
            if not re.fullmatch(r'"(?:[^"\\]|\\.)*"', value):
                sys.exit("FATAL: invalid Kconfig string: " + symbol)
            return re.sub(r'\\(.)', r'\1', value[1:-1])
    return ""

firmware = kconfig_string("CONFIG_EXTRA_FIRMWARE").split()
base = kconfig_string("CONFIG_EXTRA_FIRMWARE_DIR")
if firmware:
    if not base:
        sys.exit("FATAL: CONFIG_EXTRA_FIRMWARE is set but CONFIG_EXTRA_FIRMWARE_DIR is empty")
    # builtin/Makefile uses this value as Make prerequisites, a shell string
    # and an assembler .incbin path, without quoting those syntaxes.
    if any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 or
           c in '\"\\$`#:%*?[];' for c in base):
        sys.exit(f"FATAL: firmware directory contains characters unsupported by "
                 f"Kbuild firmware Makefile: {base!r}")
    directory = Path(sys.argv[2]) / base
    if not directory.is_dir():
        sys.exit(f"FATAL: EXTRA_FIRMWARE_DIR does not exist: {directory}")
    for name in firmware:
        if not (directory / name).is_file():
            sys.exit(f"FATAL: firmware file missing: {directory / name}\n"
                     "       (request the blob in a fragment or pass -f <dir>)")
PYFW

if [ $DRY_RUN -eq 1 ]; then
	lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER" "$INITIAL_SOURCE_COMMIT"
	CONFIG_HASH="$("${LEDGER_CLI[@]}" hash-config "$OUT_DIR/.config" --abi "$CURRENT_ABI")"
	if [ ! -e "$REQUESTED_OUT/.build-complete" ]; then
		mv "$OUT_DIR/.config" "$REQUESTED_OUT/.config"
	fi
	echo "== Dry-run completed: all configs, ABI gates, and ledger assertions evaluated successfully =="
	echo "   .config sha256 (normalized): $CONFIG_HASH"
	echo "   Register this value as CONFIG_SHA256 for the next ABI in configs/kernel-abi.ledger."
	exit 0
fi

echo "== building =="
# LOCALVERSION= is not optional - see the comment at the top.
make O="$OUT_DIR" "${MAKE_ARGS[@]}" LOCALVERSION=

echo "== verifying KERNELRELEASE =="
# Read the value baked in at build time (include/config/kernel.release)
# rather than re-evaluating `make kernelrelease`: without LOCALVERSION= on
# that query, scripts/setlocalversion would re-derive a suffix from the
# current git state (a tree past its tag yields "+") and the assertion
# would test something other than what was actually built.
KERNELRELEASE="$(<"$OUT_DIR/include/config/kernel.release")"
echo "KERNELRELEASE: $KERNELRELEASE"
if [ "$KERNELRELEASE" != "$EXPECTED_KERNELRELEASE" ]; then
	echo "FATAL: KERNELRELEASE is '$KERNELRELEASE', expected '$EXPECTED_KERNELRELEASE'" >&2
	echo "       (-dirty/+ suffixes break module directory matching)" >&2
	exit 1
fi

# Kbuild only cleans kernel/ in MODLIB, leaving updates/ and extra/ behind.
# Never let an earlier install contribute to this build, including when the
# new configuration has no loadable modules at all.
(
	MOD_STAGE="$(mktemp -d "$OUT_DIR/.lmi-modules.XXXXXX")"
	trap 'rm -rf "$MOD_STAGE"' EXIT
	mkdir -p "$MOD_STAGE/lib/modules/$KERNELRELEASE"
	if grep -q '^CONFIG_.*=m$' "$OUT_DIR/.config"; then
		MOD_INSTALL_ARGS=()
		# The full DWARF used to produce vmlinux BTF is build-time data.
		if grep -qx 'CONFIG_DEBUG_INFO_BTF=y' "$OUT_DIR/.config"; then
			MOD_INSTALL_ARGS+=(INSTALL_MOD_STRIP=1)
		fi
		echo "== installing modules into clean staging directory =="
		make O="$OUT_DIR" "${MAKE_ARGS[@]}" LOCALVERSION= INSTALL_MOD_PATH="$MOD_STAGE" \
			"${MOD_INSTALL_ARGS[@]}" modules_install
	fi
	python3 "$REPO_ROOT/lmi/scripts/payload_manifest.py" validate-modules \
		"$OUT_DIR" "$KERNELRELEASE" "$MOD_STAGE/lib/modules/$KERNELRELEASE"
	mkdir -p "$OUT_DIR/lib/modules"
	rm -rf "$OUT_DIR/lib/modules/$KERNELRELEASE"
	mv "$MOD_STAGE/lib/modules/$KERNELRELEASE" "$OUT_DIR/lib/modules/"
)

lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER" "$INITIAL_SOURCE_COMMIT"
validate_config_sha256

echo "== artifacts =="
for artifact in \
	"$OUT_DIR/.config" \
	"$OUT_DIR/System.map" \
	"$OUT_DIR/include/generated/utsrelease.h" \
	"$OUT_DIR/arch/arm64/boot/vmlinuz.efi" \
	"$OUT_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dtb"; do
	[ -s "$artifact" ] || {
		echo "FATAL: required kernel build artifact missing or empty: $artifact" >&2
		exit 1
	}
done
cp "$OUT_DIR/.config" "$OUT_DIR/config-$EXPECTED_KERNELRELEASE"
cp "$OUT_DIR/arch/arm64/boot/vmlinuz.efi" "$OUT_DIR/vmlinuz-$EXPECTED_KERNELRELEASE.efi"
cp "$OUT_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dtb" \
	"$OUT_DIR/sm8250-xiaomi-lmi-$EXPECTED_KERNELRELEASE.dtb"

(
	cd "$OUT_DIR"
	sha256sum \
		"vmlinuz-$EXPECTED_KERNELRELEASE.efi" \
		"sm8250-xiaomi-lmi-$EXPECTED_KERNELRELEASE.dtb" \
		"config-$EXPECTED_KERNELRELEASE" \
		> "SHA256SUMS-$EXPECTED_KERNELRELEASE"
)

ls -l "$OUT_DIR"/vmlinuz-*.efi "$OUT_DIR"/*.dtb "$OUT_DIR"/SHA256SUMS-*
lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER" "$INITIAL_SOURCE_COMMIT"

python3 "$REPO_ROOT/lmi/scripts/payload_manifest.py" write "$OUT_DIR" "$KERNELRELEASE"

# Completion stamp consumed by package-deb.sh.  It binds the packaged
# artifacts to the exact commit and merged config that produced them.
(
STAMP_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD)"
STAMP_CONFIG="$(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py" hash-config "$OUT_DIR/.config" --abi "${CURRENT_ABI}")"
STAMP_SCHEME="$(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py" hash-scheme --abi "${CURRENT_ABI}")"
STAMP_MANIFEST="$(sha256sum "$OUT_DIR/.payload-manifest.json" | awk '{print $1}')"
STAMP_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if [[ ! "$STAMP_COMMIT" =~ ^[0-9a-f]{40}$ ]] ||
   [[ ! "$STAMP_CONFIG" =~ ^[0-9a-f]{64}$ ]] ||
   [[ ! "$STAMP_MANIFEST" =~ ^[0-9a-f]{64}$ ]] ||
   [[ ! "$STAMP_SCHEME" =~ ^(raw|normalized)$ ]] ||
   [[ ! "$STAMP_TIME" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
    echo "FATAL: invalid build completion metadata" >&2
    exit 1
fi
STAMP_TMP="$(mktemp "$OUT_DIR/.build-complete.XXXXXX")"
trap 'rm -f "$STAMP_TMP"' EXIT
cat > "$STAMP_TMP" <<EOF
verified=$((1 - BYPASS_LEDGER))
commit=$STAMP_COMMIT
kernelrelease=$KERNELRELEASE
# The completion stamp records the normalized hash used by ABI 38+ ledger rows,
# so package-deb.sh compares the same value the ledger records.
config_sha256=$STAMP_CONFIG
config_hash_abi=${CURRENT_ABI}
config_hash_scheme=$STAMP_SCHEME
payload_manifest_sha256=$STAMP_MANIFEST
built_at=$STAMP_TIME
EOF
lmi_check_current_ledger "$LEDGER_FILE" "$LEDGER_SNAPSHOT" "$TARGET_ABI" "$BYPASS_LEDGER"
mv "$STAMP_TMP" "$OUT_DIR/.build-complete"
)

echo "== done: KERNELRELEASE $KERNELRELEASE (verified=$((1 - BYPASS_LEDGER))) =="
