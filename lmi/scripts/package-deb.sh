#!/usr/bin/env bash
# package-deb.sh — Package built lmi kernel into a standard Debian/Ubuntu .deb
#
# Generates: linux-image-<release>_<release>-<build>_arm64.deb
#            (e.g. linux-image-7.3.3-66-stable-lmi_7.3.3-66-stable-lmi-1_arm64.deb)
# Follows Debian/Ubuntu kernel packaging layout (references/ubuntu.md §2 & §3):
#   /boot/vmlinuz-<release>
#   /boot/config-<release>
#   /boot/System.map-<release>
#   /usr/lib/linux-image-<release>/sm8250-xiaomi-lmi.dtb
#   /lib/modules/<release>/ (modules.builtin, modules.builtin.modinfo, modules.order)
#
# Maintainer scripts:
#   postinst: triggers linux-update hooks (/etc/kernel/postinst.d/*)
#   postrm: triggers /etc/kernel/postrm.d/*

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$REPO_ROOT/lmi/scripts/source-state.sh"
OUT_DIR=""
TARGET_ABI=""
LEDGER_FILE=""
BYPASS_LEDGER=0

usage() {
    cat <<EOF
Usage: $0 [options] [out-dir]

Options:
  -O, --out-dir <dir>      Kernel build output directory (default: out/)
  -a, --abi <num>          Target ABI number from kernel-abi.ledger (default: current)
  --ledger <path>          Path to kernel-abi.ledger
  --force-ledger-bypass    Bypass ABI, commit, and config sha256 assertion (debug only)
  --bypass-ledger          Alias for --force-ledger-bypass
  -h, --help               Show this help message and exit
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
    -O|--out-dir)
        [ -n "${2:-}" ] || { echo "ERROR: $1 requires a directory" >&2; exit 2; }
        OUT_DIR="$2"; shift 2 ;;
    --out-dir=*)
        [ -n "${1#*=}" ] || { echo "ERROR: --out-dir requires a directory" >&2; exit 2; }
        OUT_DIR="${1#*=}"; shift ;;
    -a|--abi)
        [ -n "${2:-}" ] || { echo "ERROR: $1 requires an ABI number" >&2; exit 2; }
        [[ "$2" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --abi requires a positive integer (>= 1)" >&2; exit 2; }
        TARGET_ABI="$2"; shift 2 ;;
    --abi=*)
        TARGET_ABI="${1#*=}"
        [[ "$TARGET_ABI" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --abi requires a positive integer (>= 1)" >&2; exit 2; }
        shift ;;
    --ledger)
        [ -n "${2:-}" ] || { echo "ERROR: $1 requires a ledger path" >&2; exit 2; }
        LEDGER_FILE="$2"; shift 2 ;;
    --ledger=*)
        [ -n "${1#*=}" ] || { echo "ERROR: --ledger requires a ledger path" >&2; exit 2; }
        LEDGER_FILE="${1#*=}"; shift ;;
    --force-ledger-bypass|--bypass-ledger) BYPASS_LEDGER=1; shift ;;
    -h|--help)
        usage
        exit 0
        ;;
    -*)
        echo "unknown option: $1" >&2
        exit 2
        ;;
    *)
        if [ -z "$OUT_DIR" ]; then
            OUT_DIR="$1"
            shift
        else
            echo "unexpected positional argument: $1" >&2
            exit 2
        fi
        ;;
    esac
done

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out}"
# A relative -O means the same thing as it does in build-kernel.sh: a path
# below REPO_ROOT.  Resolve it once here so the stamp, .config and module
# paths always point at the tree build-kernel.sh filled in, no matter which
# directory the caller happens to be in.
case "$OUT_DIR" in
/*) ;;
*) OUT_DIR="$(realpath -m -- "$REPO_ROOT/$OUT_DIR")" ;;
esac
if [ "$BYPASS_LEDGER" -eq 1 ]; then
    echo "WARNING: --force-ledger-bypass is enabled; this is an unverified debug operation" >&2
fi

lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER"
INITIAL_SOURCE_COMMIT="$LMI_SOURCE_COMMIT"

# Locate ledger file (shared helper in source-state.sh); an explicit --ledger
# path is resolved against the caller's cwd before anything changes directory.
LEDGER_FILE="$(lmi_locate_ledger "$REPO_ROOT" "${LEDGER_FILE:-}")" || LEDGER_FILE=""

# Resolve the ABI record through the single ledger parser (lmi/scripts/kernel_ledger.py).
LEDGER_CLI=(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py")
LEDGER_ABI=""
LEDGER_KERNELRELEASE=""
LEDGER_COMMIT=""
LEDGER_CONFIG_HASH=""
LEDGER_STATUS=""
LEDGER_DATE=""
LEDGER_HASH_SCHEME=""

if [ -z "$LEDGER_FILE" ] || [ ! -f "$LEDGER_FILE" ]; then
    if [ $BYPASS_LEDGER -eq 0 ]; then
        echo "FATAL: kernel-abi.ledger not found; pass --ledger <path>" >&2
        echo "       (or --force-ledger-bypass for local debugging)" >&2
        exit 1
    fi
else
    SHOW_ARGS=(show --ledger "$LEDGER_FILE")
    if [ -n "$TARGET_ABI" ]; then
        SHOW_ARGS+=(--abi "$TARGET_ABI" --allow-superseded)
    fi
    LEDGER_ENV="$("${LEDGER_CLI[@]}" "${SHOW_ARGS[@]}")" || {
        echo "FATAL: cannot resolve ABI record from ${LEDGER_FILE}" >&2
        exit 1
    }
    eval "$LEDGER_ENV"
    # The parser prints the ledger field names; keep the historical shell
    # variable names used throughout this script.
    LEDGER_KERNELRELEASE="$LEDGER_RELEASE"
    LEDGER_CONFIG_HASH="$LEDGER_CONFIG_SHA256"
fi

# Reproducible packaging: timestamps come from SOURCE_DATE_EPOCH, defaulting to
# the ledger commit time (stable for a given ABI).  Every generated file and the
# ar members of the .deb are then pinned to that instant, so two builds of the
# same tree/ABI produce byte-identical packages.
if [ -z "${SOURCE_DATE_EPOCH:-}" ]; then
    if [ -n "${LEDGER_COMMIT:-}" ]; then
        SOURCE_DATE_EPOCH="$(git -C "$REPO_ROOT" show -s --format=%ct "$LEDGER_COMMIT" 2>/dev/null || true)"
    fi
    if [ -z "${SOURCE_DATE_EPOCH:-}" ] && [ -n "${LEDGER_DATE:-}" ]; then
        SOURCE_DATE_EPOCH="$(date -u -d "${LEDGER_DATE} 00:00:00" +%s 2>/dev/null || true)"
    fi
    SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-0}"
fi
export SOURCE_DATE_EPOCH

# Acquire the shared output lock before reading any build identity or payload.
mkdir -p "$OUT_DIR"
exec 9>"$OUT_DIR/.build.lock"
if ! flock -n 9; then
    echo "FATAL: another build or packaging run is already using $OUT_DIR" >&2
    exit 1
fi

# Package the compiled identity, never relabel an old kernel from the ledger.
if [ ! -s "${OUT_DIR}/include/config/kernel.release" ]; then
    echo "FATAL: kernel.release missing or empty in ${OUT_DIR}. Run build-kernel.sh first." >&2
    exit 1
fi
KERNELRELEASE="$(<"${OUT_DIR}/include/config/kernel.release")"
if [[ ! "$KERNELRELEASE" =~ $LMI_RELEASE_RE ]]; then
    echo "FATAL: invalid compiled KERNELRELEASE: ${KERNELRELEASE}" >&2
    exit 1
fi
if ! grep -Fqx "#define UTS_RELEASE \"${KERNELRELEASE}\"" "${OUT_DIR}/include/generated/utsrelease.h"; then
    echo "FATAL: compiled UTS_RELEASE does not match kernel.release" >&2
    exit 1
fi

# The completion stamp binds the packaged artifacts to the build that produced
# them.  Without it a failed or interrupted build can leave an old vmlinuz next
# to a freshly regenerated .config, and the ledger checks below would still pass.
BUILD_STAMP="${OUT_DIR}/.build-complete"
# Initialised up front: the stamp is optional under --force-ledger-bypass, and
# `set -u` must not turn a missing stamp into an unbound-variable crash.
STAMP_RELEASE=""
STAMP_COMMIT=""
STAMP_CONFIG=""
STAMP_SCHEME=""
STAMP_HASH_ABI=""
CUR_COMMIT_STAMP=""
CUR_CONFIG_STAMP=""
if [ ! -s "$BUILD_STAMP" ]; then
    if [ $BYPASS_LEDGER -eq 1 ]; then
        echo "WARNING: missing build completion stamp; packaging unverified artifacts" >&2
    else
        echo "FATAL: ${BUILD_STAMP} is missing; run build-kernel.sh to completion first" >&2
        exit 1
    fi
else
    STAMP_RELEASE="$(awk -F= '$1 == "kernelrelease" { print $2 }' "$BUILD_STAMP")"
    STAMP_COMMIT="$(awk -F= '$1 == "commit" { print $2 }' "$BUILD_STAMP")"
    STAMP_CONFIG="$(awk -F= '$1 == "config_sha256" { print $2 }' "$BUILD_STAMP")"
    CUR_COMMIT_STAMP="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
    STAMP_SCHEME="$(awk -F= '$1 == "config_hash_scheme" { print $2 }' "$BUILD_STAMP")"
    STAMP_HASH_ABI="$(awk -F= '$1 == "config_hash_abi" { print $2 }' "$BUILD_STAMP")"
    if [ -z "$STAMP_HASH_ABI" ]; then
        # 7.3.3-66-stable-lmi -> 66; the release always carries the ABI.
        STAMP_HASH_ABI="${KERNELRELEASE#*-}"
        STAMP_HASH_ABI="${STAMP_HASH_ABI%%-*}"
    fi
    # The expected token comes from the ledger module, never from a literal, so
    # the build and the packager cannot drift apart (BLD-06).
    REQUIRED_STAMP_SCHEME="$(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py" hash-scheme --abi "$STAMP_HASH_ABI")"
    if [ "$STAMP_SCHEME" != "$REQUIRED_STAMP_SCHEME" ]; then
        echo "FATAL: build stamp has no ${REQUIRED_STAMP_SCHEME} config hash (scheme='${STAMP_SCHEME:-<missing>}')" >&2
        echo "       Rebuild with the current build-kernel.sh; raw-hash stamps are obsolete." >&2
        exit 1
    fi
    CUR_CONFIG_STAMP="$(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py" hash-config "${OUT_DIR}/.config" --abi "$STAMP_HASH_ABI")"
    if [ "$STAMP_RELEASE" != "$KERNELRELEASE" ] ||
       [ "$STAMP_COMMIT" != "$CUR_COMMIT_STAMP" ] ||
       [ "$STAMP_CONFIG" != "$CUR_CONFIG_STAMP" ]; then
        echo "ERROR: build completion stamp does not match the current artifacts" >&2
        echo "       stamp release: ${STAMP_RELEASE:-<missing>} / compiled: ${KERNELRELEASE}" >&2
        echo "       stamp commit:  ${STAMP_COMMIT:-<missing>} / current:  ${CUR_COMMIT_STAMP}" >&2
        echo "       stamp config:  ${STAMP_CONFIG:-<missing>} / current:  ${CUR_CONFIG_STAMP}" >&2
        if [ $BYPASS_LEDGER -eq 1 ]; then
            echo "WARNING: stale build stamp accepted via --force-ledger-bypass" >&2
        else
            echo "FATAL: refusing to package stale or mixed build artifacts" >&2
            exit 1
        fi
    else
        python3 "$REPO_ROOT/lmi/scripts/payload_manifest.py" verify "$OUT_DIR" "$KERNELRELEASE"
        echo "  [OK] Build completion stamp verified"
    fi
fi

# Assertions against kernel-abi.ledger
if [ -f "${LEDGER_FILE}" ] && [ -n "${LEDGER_KERNELRELEASE:-}" ]; then
    echo "== Validating against kernel-abi.ledger (ABI ${LEDGER_ABI}: ${LEDGER_KERNELRELEASE}) =="

    # 1. KERNELRELEASE check
    if [ "$KERNELRELEASE" != "$LEDGER_KERNELRELEASE" ]; then
        echo "ERROR: Package KERNELRELEASE (${KERNELRELEASE}) does not match ledger recorded (${LEDGER_KERNELRELEASE})!" >&2
        if [ $BYPASS_LEDGER -eq 1 ]; then
            echo "WARNING: KERNELRELEASE assertion bypassed via --force-ledger-bypass" >&2
        else
            echo "FATAL: Refusing to package unverified kernel release without ledger match." >&2
            echo "       (Pass --force-ledger-bypass for local testing/debugging)" >&2
            exit 1
        fi
    else
        echo "  [OK] KERNELRELEASE verified: ${KERNELRELEASE}"
    fi

    # 2. Git commit check
    if [ -n "${LEDGER_COMMIT:-}" ]; then
        CUR_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
        if [ -z "$CUR_COMMIT" ]; then
            echo "FATAL: cannot verify kernel source commit against kernel-abi.ledger" >&2
            [ $BYPASS_LEDGER -eq 1 ] || exit 1
        elif [ "$CUR_COMMIT" != "$LEDGER_COMMIT" ]; then
            echo "ERROR: Git commit mismatch against kernel-abi.ledger (ABI ${LEDGER_ABI})!" >&2
            echo "       Current repo commit: ${CUR_COMMIT:0:12} (${CUR_COMMIT})" >&2
            echo "       Ledger recorded:     ${LEDGER_COMMIT}" >&2
            if [ $BYPASS_LEDGER -eq 1 ]; then
                echo "WARNING: Git commit check bypassed via --force-ledger-bypass" >&2
            else
                echo "FATAL: Unregistered Git commit. Only verified commits in kernel-abi.ledger may be packaged." >&2
                echo "       (Pass --force-ledger-bypass for local testing/debugging)" >&2
                exit 1
            fi
        else
            echo "  [OK] Git commit verified: ${LEDGER_COMMIT}"
        fi
    fi

    # 3. .config SHA256 check (normalized-hash scheme, see kernel_ledger.py)
    if [ -n "${LEDGER_CONFIG_HASH:-}" ]; then
        VERIFY_ARGS=(verify-config --ledger "$LEDGER_FILE" --config "${OUT_DIR}/.config")
        if [ -n "${TARGET_ABI:-}" ]; then
            VERIFY_ARGS+=(--abi "$TARGET_ABI" --allow-superseded)
        fi
        if [ $BYPASS_LEDGER -eq 1 ]; then
            VERIFY_ARGS+=(--bypass)
        fi
        "${LEDGER_CLI[@]}" "${VERIFY_ARGS[@]}" || exit 1
    fi
else
    if [ $BYPASS_LEDGER -eq 0 ]; then
        echo "FATAL: configs/kernel-abi.ledger not found and --force-ledger-bypass not set." >&2
        exit 1
    fi
fi

# The release string already carries the ABI (7.3.3-61-stable-lmi), so the
# package name and its upstream version are unique per build; the Debian
# revision stays 1 and a new ABI is a new package, never a re-upload.
PKG_VERSION="1"
PKG_NAME="linux-image-${KERNELRELEASE}"
DEB_NAME="${PKG_NAME}_${KERNELRELEASE}-${PKG_VERSION}_arm64.deb"

echo "== Packaging ${PKG_NAME} (${DEB_NAME}) =="

PKG_WORK_DIR="$(mktemp -d "$OUT_DIR/.lmi-package.XXXXXX")"
trap 'rm -rf "$PKG_WORK_DIR"' EXIT
PKG_DIR="$PKG_WORK_DIR/root"
mkdir -p "${PKG_DIR}/DEBIAN"
mkdir -p "${PKG_DIR}/boot"
mkdir -p "${PKG_DIR}/usr/lib/linux-image-${KERNELRELEASE}"
mkdir -p "${PKG_DIR}/lib/modules/${KERNELRELEASE}"

# 1. Install kernel binary and boot artifacts
# Note: K30 Pro U-Boot loads EFI stub kernel directly
if [ -s "${OUT_DIR}/arch/arm64/boot/vmlinuz.efi" ]; then
    cp "${OUT_DIR}/arch/arm64/boot/vmlinuz.efi" "${PKG_DIR}/boot/vmlinuz-${KERNELRELEASE}"
elif [ -s "${OUT_DIR}/vmlinuz-${KERNELRELEASE}.efi" ]; then
    cp "${OUT_DIR}/vmlinuz-${KERNELRELEASE}.efi" "${PKG_DIR}/boot/vmlinuz-${KERNELRELEASE}"
else
    echo "FATAL: vmlinuz.efi not found in ${OUT_DIR}" >&2
    exit 1
fi

if [ -s "${OUT_DIR}/.config" ]; then
    cp "${OUT_DIR}/.config" "${PKG_DIR}/boot/config-${KERNELRELEASE}"
elif [ -s "${OUT_DIR}/config-${KERNELRELEASE}" ]; then
    cp "${OUT_DIR}/config-${KERNELRELEASE}" "${PKG_DIR}/boot/config-${KERNELRELEASE}"
else
    echo "FATAL: kernel .config missing or empty in ${OUT_DIR}" >&2
    exit 1
fi

if [ -s "${OUT_DIR}/System.map" ]; then
    cp "${OUT_DIR}/System.map" "${PKG_DIR}/boot/System.map-${KERNELRELEASE}"
elif [ -s "${OUT_DIR}/System.map-${KERNELRELEASE}" ]; then
    cp "${OUT_DIR}/System.map-${KERNELRELEASE}" "${PKG_DIR}/boot/System.map-${KERNELRELEASE}"
else
    echo "FATAL: System.map missing or empty in ${OUT_DIR}" >&2
    exit 1
fi

# 2. Install device tree blob (support both flat and qcom/ subfolder paths)
mkdir -p "${PKG_DIR}/usr/lib/linux-image-${KERNELRELEASE}/qcom"
DTB_SRC=""
for dtb_candidate in \
    "${OUT_DIR}/arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dtb" \
    "${OUT_DIR}/sm8250-xiaomi-lmi-${KERNELRELEASE}.dtb" \
    "${OUT_DIR}/sm8250-xiaomi-lmi.dtb"; do
    if [ -s "$dtb_candidate" ]; then
        DTB_SRC="$dtb_candidate"
        break
    fi
done

if [ -n "$DTB_SRC" ]; then
    cp "$DTB_SRC" "${PKG_DIR}/usr/lib/linux-image-${KERNELRELEASE}/sm8250-xiaomi-lmi.dtb"
    cp "$DTB_SRC" "${PKG_DIR}/usr/lib/linux-image-${KERNELRELEASE}/qcom/sm8250-xiaomi-lmi.dtb"
else
    echo "FATAL: sm8250-xiaomi-lmi.dtb not found in ${OUT_DIR}" >&2
    exit 1
fi

# 3. A modular configuration must ship every module that this build produced.
MODULE_DIR="${OUT_DIR}/lib/modules/${KERNELRELEASE}"
if grep -q '^CONFIG_.*=m$' "${PKG_DIR}/boot/config-${KERNELRELEASE}"; then
    if [ ! -d "$MODULE_DIR" ] || [ ! -s "${OUT_DIR}/modules.order" ]; then
        echo "FATAL: modular kernel requires installed modules and non-empty modules.order" >&2
        exit 1
    fi
    while IFS= read -r module; do
        [[ "$module" != /* && "$module" != *..* ]] || {
            echo "FATAL: invalid modules.order entry: $module" >&2; exit 1;
        }
        # Newer Kbuild records object paths; modules_install emits .ko files.
        case "$module" in
            *.o) module="${module%.o}.ko" ;;
            *.ko) ;;
            *) echo "FATAL: invalid modules.order entry: $module" >&2; exit 1 ;;
        esac
        found=0
        for suffix in '' .xz .zst .gz; do
            [ ! -s "$MODULE_DIR/kernel/$module$suffix" ] || found=1
        done
        [ "$found" -eq 1 ] || { echo "FATAL: missing installed module: $module" >&2; exit 1; }
    done < "${OUT_DIR}/modules.order"
fi
if [ -d "$MODULE_DIR" ]; then
    echo "== Installing compiled kernel modules from ${MODULE_DIR} =="
    cp -a "$MODULE_DIR/." "${PKG_DIR}/lib/modules/${KERNELRELEASE}/"
fi
# Runtime image packages contain no headers. modules_install creates host-only
# build/source symlinks; neither may escape into a published Debian package.
for link in build source; do
    target="${PKG_DIR}/lib/modules/${KERNELRELEASE}/$link"
    if [ -L "$target" ]; then
        unlink "$target"
    elif [ -e "$target" ]; then
        echo "FATAL: unexpected module header payload in runtime package: $link" >&2
        exit 1
    fi
done
python3 - "$PKG_DIR" "${PKG_DIR}/lib/modules/${KERNELRELEASE}" <<'PY'
from pathlib import Path
import os
import sys
root, modules = map(Path, sys.argv[1:])
root = root.resolve()
for path in modules.rglob('*'):
    if path.is_symlink():
        target = os.readlink(path)
        if os.path.isabs(target) or not path.resolve().is_relative_to(root):
            raise SystemExit(f'FATAL: module symlink escapes runtime package: {path.relative_to(root)}')
PY
# modules.builtin and modules.order are unconditional kbuild outputs; both are
# required.  modules.builtin.modinfo only exists when built-in code carries
# module metadata, so it is validated when present instead of demanded
# unconditionally (payload_manifest.py applies the same rule).
for metadata in modules.builtin modules.order; do
    [ -f "${OUT_DIR}/$metadata" ] || { echo "FATAL: missing module metadata: $metadata" >&2; exit 1; }
done
# Runtime paths differ from the build-tree object paths in modules.order.
sed -e 's/\.o$/.ko/' -e 's|^|kernel/|' "${OUT_DIR}/modules.order" > "${PKG_DIR}/lib/modules/${KERNELRELEASE}/modules.order"
cp "${OUT_DIR}/modules.builtin" "${PKG_DIR}/lib/modules/${KERNELRELEASE}/"
if [ -f "${OUT_DIR}/modules.builtin.modinfo" ]; then
    cp "${OUT_DIR}/modules.builtin.modinfo" "${PKG_DIR}/lib/modules/${KERNELRELEASE}/"
fi

if [ -s "${OUT_DIR}/modules.order" ]; then
    DEPMOD="$(command -v depmod || true)"
    if [ -z "$DEPMOD" ]; then
        # Non-login shells (and root-less CI) often lack /usr/sbin in PATH.
        for candidate in /usr/sbin/depmod /sbin/depmod; do
            if [ -x "$candidate" ]; then
                DEPMOD="$candidate"
                break
            fi
        done
    fi
    if [ -z "$DEPMOD" ]; then
        echo "FATAL: depmod required for modular kernel" >&2
        exit 1
    fi
    "$DEPMOD" -b "${PKG_DIR}" -F "${PKG_DIR}/boot/System.map-${KERNELRELEASE}" "${KERNELRELEASE}"
fi

# /boot is the 384 MiB `cache` vfat partition and it has to hold the active ESP
# pair, the .prev rollback pair and the versioned copies the package tooling
# expects. The uncompressed System.map costs 11 MiB of that budget and nothing
# reads it at boot, so keep it for debugging but ship it compressed.
if [ -s "${PKG_DIR}/boot/System.map-${KERNELRELEASE}" ]; then
    gzip -9 -n "${PKG_DIR}/boot/System.map-${KERNELRELEASE}"
fi

# 4. Generate Debian control file
# Filled after all payload files exist; filesystem allocation is not an input.
INSTALLED_SIZE=0

# Every ABI gets a unique package name, so dpkg would happily keep the old
# image installed next to the new one and both would compete for the 384 MiB
# /boot partition (DR-44).  Declare the other ledger ABIs as Conflicts so an
# upgrade is an atomic replacement instead of an accumulation.
CONFLICT_LIST=""
if [ -f "${LEDGER_FILE:-/nonexistent}" ]; then
    CONFLICT_LIST="$(python3 "$REPO_ROOT/lmi/scripts/kernel_ledger.py" releases --ledger "$LEDGER_FILE")" || {
        echo "FATAL: cannot read the registered ABI list from ${LEDGER_FILE}" >&2
        exit 1
    }
fi
CONFLICTS=""
if [ -n "$CONFLICT_LIST" ]; then
    # -x: this build's own release must never conflict with itself.
    CONFLICTS="$(printf '%s\n' "$CONFLICT_LIST" | grep -vx -- "$KERNELRELEASE" | sed 's/^/linux-image-/' | sort -u | paste -sd, - || true)"
fi

cat > "${PKG_DIR}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Source: linux-lmi
Version: ${KERNELRELEASE}-${PKG_VERSION}
Architecture: arm64
Maintainer: Redmi K30 Pro Linux Port <noreply@github.com>
Installed-Size: ${INSTALLED_SIZE}
Section: kernel
Priority: optional
Provides: linux-image
${CONFLICTS:+Conflicts: $CONFLICTS
Replaces: $CONFLICTS
}Pre-Depends: lmi-device-support (>= 1.2.49-1)
Depends: kmod, initramfs-tools
Description: Linux kernel for Redmi K30 Pro (SM8250 / lmi)
 Standard mainline kernel binary (EFI stub), DTB, and module metadata
 for Xiaomi Redmi K30 Pro / POCO F2 Pro.
EOF

# 5. Preserve the outgoing ABI's complete modules before dpkg removes them.
# The initial pre-69 transition installs/configures support first; later image
# packages enforce the helper's availability through Pre-Depends.
cat > "${PKG_DIR}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
case "$1" in
    remove|upgrade)
        /usr/libexec/lmi-kernel-rollback capture "@KERNELRELEASE@"
        ;;
esac
exit 0
EOF
sed -i "s|@KERNELRELEASE@|${KERNELRELEASE}|g" "${PKG_DIR}/DEBIAN/prerm"
chmod 0755 "${PKG_DIR}/DEBIAN/prerm"

# 6. Generate Debian maintainer scripts (postinst and postrm)
cat > "${PKG_DIR}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e

# Debian standard kernel hook execution
# export KERNELRELEASE
export KERNELRELEASE="@KERNELRELEASE@"

if [ -d /etc/kernel/postinst.d ]; then
    run-parts --report --exit-on-error --arg="@KERNELRELEASE@" --arg="/boot/vmlinuz-@KERNELRELEASE@" /etc/kernel/postinst.d || exit $?
fi

exit 0
EOF
sed -i "s|@KERNELRELEASE@|${KERNELRELEASE}|g" "${PKG_DIR}/DEBIAN/postinst"
chmod 0755 "${PKG_DIR}/DEBIAN/postinst"

cat > "${PKG_DIR}/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e

export KERNELRELEASE="@KERNELRELEASE@"

if [ -d /etc/kernel/postrm.d ]; then
    run-parts --report --exit-on-error --arg="@KERNELRELEASE@" --arg="/boot/vmlinuz-@KERNELRELEASE@" /etc/kernel/postrm.d || exit $?
fi

exit 0
EOF
sed -i "s|@KERNELRELEASE@|${KERNELRELEASE}|g" "${PKG_DIR}/DEBIAN/postrm"
chmod 0755 "${PKG_DIR}/DEBIAN/postrm"

# 6. Debian changelog (required by policy 12.7 for every binary package).
DOC_DIR="${PKG_DIR}/usr/share/doc/${PKG_NAME}"
mkdir -p "$DOC_DIR"
RFC2822_DATE="$(date -u -R -d "@${SOURCE_DATE_EPOCH}")"
{
    cat <<EOF
${PKG_NAME} (${KERNELRELEASE}-${PKG_VERSION}) unstable; urgency=medium

  * Kernel ${KERNELRELEASE} packaged from ABI ${LEDGER_ABI:-unregistered}${LEDGER_COMMIT:+ (${LEDGER_COMMIT})}.
  * Configuration hash scheme: ${LEDGER_HASH_SCHEME:-unregistered}.
  * Reproducible build: timestamps pinned to SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}.

 -- Redmi K30 Pro Linux Port <noreply@github.com>  ${RFC2822_DATE}

EOF
} | gzip -9n > "${DOC_DIR}/changelog.Debian.gz"

# Debian Installed-Size: logical bytes rounded to KiB per entry, with 1 KiB
# for directories/symlinks; exclude package control metadata entirely.
INSTALLED_SIZE=$(python3 - "$PKG_DIR" <<'PY'
from pathlib import Path
import sys
root = Path(sys.argv[1])
print(sum((p.stat().st_size + 1023) // 1024 if p.is_file() and not p.is_symlink() else 1
          for p in root.rglob('*') if p.relative_to(root).parts[0] != 'DEBIAN'))
PY
)
sed -i "s/^Installed-Size:.*/Installed-Size: $INSTALLED_SIZE/" "$PKG_DIR/DEBIAN/control"

# 7. Pin mtimes so dpkg-deb produces a reproducible archive (the ar member
#    timestamps and every payload file derive from these mtimes).
find "${PKG_DIR}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

# 8. Build the deb package
mkdir -p "${OUT_DIR}"
dpkg-deb -Zxz --build --root-owner-group "${PKG_DIR}" "${PKG_WORK_DIR}/${DEB_NAME}"
lmi_check_source_state "$REPO_ROOT" "$BYPASS_LEDGER" "$INITIAL_SOURCE_COMMIT"
if [ -s "$BUILD_STAMP" ]; then
    if [ "$STAMP_RELEASE" = "$KERNELRELEASE" ] && [ "$STAMP_CONFIG" = "$CUR_CONFIG_STAMP" ]; then
        python3 "$REPO_ROOT/lmi/scripts/payload_manifest.py" verify "$OUT_DIR" "$KERNELRELEASE"
    else
        # Only reachable with --force-ledger-bypass: the stamp check above
        # already fails closed on a mismatch.
        echo "NOTE: build stamp does not describe this package; payload manifest verification skipped" >&2
    fi
else
    echo "NOTE: no build completion stamp; payload manifest verification skipped" >&2
fi
mv "${PKG_WORK_DIR}/${DEB_NAME}" "${OUT_DIR}/${DEB_NAME}"

echo "== Successfully built package: ${OUT_DIR}/${DEB_NAME} =="
ls -lh "${OUT_DIR}/${DEB_NAME}"
