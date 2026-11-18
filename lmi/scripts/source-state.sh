#!/usr/bin/env bash
# Shared release-build guard. Output directories must be ignored by Git or
# outside the source tree; untracked source files are part of the dirty state.

lmi_source_state_error() {
	local bypass="$1"
	shift
	if [ "$bypass" -eq 1 ]; then
		printf 'WARNING: source identity check bypassed for debugging: %s\n' "$*" >&2
		return 0
	fi
	printf 'FATAL: %s\n' "$*" >&2
	return 1
}

lmi_check_source_state() {
	local repo="$1" bypass="$2" expected_commit="${3:-}"
	local status

	LMI_SOURCE_COMMIT=""
	# `set -e` in the caller aborts on the failing lmi_source_state_error before
	# any trailing `return "$?"` could run, so the status is propagated
	# explicitly here: `|| return 1` fails closed, and the `return 0` that
	# follows preserves the bypass (warn-and-stop) path.
	if ! LMI_SOURCE_COMMIT="$(git -C "$repo" rev-parse --verify HEAD 2>/dev/null)"; then
		lmi_source_state_error "$bypass" "cannot read kernel source HEAD" || return 1
		return 0
	fi
	if [ -n "$expected_commit" ] && [ "$LMI_SOURCE_COMMIT" != "$expected_commit" ]; then
		lmi_source_state_error "$bypass" "kernel source HEAD changed during the operation" || return 1
	fi
	if ! status="$(git -C "$repo" status --porcelain=v1 --untracked-files=all --ignore-submodules=none)"; then
		lmi_source_state_error "$bypass" "cannot inspect kernel source working tree" || return 1
		return 0
	fi
	if [ -n "$status" ]; then
		lmi_source_state_error "$bypass" \
			"kernel source tree is dirty (tracked, staged, or untracked files); commit changes or use --force-ledger-bypass for debugging" || return 1
	fi
}

# Canonical release-name pattern for `<upstream>-<abi>-stable-lmi` (ABI61+)
# and the historical `<upstream>-lmi<n>` form.  Shared by the build and
# packaging scripts so a release can never be accepted by one and rejected
# by the other.
LMI_RELEASE_RE='^[0-9]+\.[0-9]+\.[0-9]+(-([1-9][0-9]*-)?stable-lmi|-lmi[1-9][0-9]*)$'

# Historical ledger rows may carry an abbreviated object name.  Git must
# resolve it unambiguously to a commit before callers compare it with HEAD.
lmi_resolve_commit() {
	git -C "$1" rev-parse --verify "${2}^{commit}" 2>/dev/null
}

# Locate configs/kernel-abi.ledger: an explicit path wins, otherwise look
# next to the kernel checkout (integration repository layout) and inside it.
lmi_locate_ledger() {
	local repo="$1" explicit="${2:-}" candidate

	if [ -n "$explicit" ]; then
		realpath -m -- "$explicit"
		return 0
	fi
	for candidate in "$repo/../configs/kernel-abi.ledger" "$repo/configs/kernel-abi.ledger"; do
		if [ -f "$candidate" ]; then
			realpath -m -- "$candidate"
			return 0
		fi
	done
	return 1
}

# The caller owns cleanup. Read the ledger once for all parser invocations.
lmi_snapshot_ledger() {
	LEDGER_SNAPSHOT="$(mktemp)" || return 1
	cp -- "$1" "$LEDGER_SNAPSHOT"
}

lmi_check_current_ledger() {
	local ledger="$1" snapshot="$2" abi="$3" bypass="$4"

	if [ -z "$abi" ] && [ "$bypass" -eq 0 ] && ! cmp -s -- "$ledger" "$snapshot"; then
		echo "FATAL: kernel ABI ledger changed during the operation: $ledger" >&2
		return 1
	fi
}

# Shared completion/payload checks for packaging and --check-ledger.
# STAMP_* and CUR_CONFIG_STAMP remain available for the final packaging check.
lmi_check_build_complete() {
	local repo="$1" out="$2" release="$3" bypass="$4" require_complete="${5:-0}"

	# The completion stamp binds the packaged artifacts to the build that produced
	# them.  Without it a failed or interrupted build can leave an old vmlinuz next
	# to a freshly regenerated .config, and the ledger checks below would still pass.
	BUILD_STAMP="${out}/.build-complete"
	# A debug package may lack a stamp; --check-ledger still requires completion.
	# Initialise outputs so a missing stamp cannot cause an unbound-variable crash.
	STAMP_RELEASE=""
	STAMP_COMMIT=""
	STAMP_CONFIG=""
	STAMP_SCHEME=""
	STAMP_HASH_ABI=""
	CUR_COMMIT_STAMP=""
	CUR_CONFIG_STAMP=""
	if [ ! -s "$BUILD_STAMP" ]; then
		if [ "$bypass" -eq 1 ] && [ "$require_complete" -eq 0 ]; then
			echo "WARNING: missing build completion stamp; packaging unverified artifacts" >&2
		else
			echo "FATAL: ${BUILD_STAMP} is missing; run build-kernel.sh to completion first" >&2
			return 1
		fi
	else
		local verified
		verified="$(awk -F= '$1 == "verified" { print $2 }' "$BUILD_STAMP")"
		if [ "$verified" != 1 ]; then
			if [ "$bypass" -eq 1 ]; then
				echo "WARNING: build stamp is unverified; packaging/checking debug artifacts" >&2
			else
				echo "FATAL: build stamp is unverified or predates verification tracking" >&2
				echo "       Rebuild without --force-ledger-bypass before validating or packaging." >&2
				return 1
			fi
		fi
		STAMP_RELEASE="$(awk -F= '$1 == "kernelrelease" { print $2 }' "$BUILD_STAMP")"
		STAMP_COMMIT="$(awk -F= '$1 == "commit" { print $2 }' "$BUILD_STAMP")"
		STAMP_CONFIG="$(awk -F= '$1 == "config_sha256" { print $2 }' "$BUILD_STAMP")"
		CUR_COMMIT_STAMP="$(git -C "$repo" rev-parse HEAD 2>/dev/null || true)"
		STAMP_SCHEME="$(awk -F= '$1 == "config_hash_scheme" { print $2 }' "$BUILD_STAMP")"
		STAMP_HASH_ABI="$(awk -F= '$1 == "config_hash_abi" { print $2 }' "$BUILD_STAMP")"
		if [ -z "$STAMP_HASH_ABI" ]; then
			# 7.3.3-66-stable-lmi -> 66; the release always carries the ABI.
			STAMP_HASH_ABI="${release#*-}"
			STAMP_HASH_ABI="${STAMP_HASH_ABI%%-*}"
		fi
		# The expected token comes from the ledger module, never from a literal, so
		# the build and the packager cannot drift apart (BLD-06).
		REQUIRED_STAMP_SCHEME="$(python3 "$repo/lmi/scripts/kernel_ledger.py" hash-scheme --abi "$STAMP_HASH_ABI")"
		if [ "$STAMP_SCHEME" != "$REQUIRED_STAMP_SCHEME" ]; then
			echo "FATAL: build stamp has no ${REQUIRED_STAMP_SCHEME} config hash (scheme='${STAMP_SCHEME:-<missing>}')" >&2
			echo "       Rebuild with the current build-kernel.sh; raw-hash stamps are obsolete." >&2
			return 1
		fi
		CUR_CONFIG_STAMP="$(python3 "$repo/lmi/scripts/kernel_ledger.py" hash-config "${out}/.config" --abi "$STAMP_HASH_ABI")"
		if [ "$STAMP_RELEASE" != "$release" ] ||
		   [ "$STAMP_COMMIT" != "$CUR_COMMIT_STAMP" ] ||
		   [ "$STAMP_CONFIG" != "$CUR_CONFIG_STAMP" ]; then
			echo "ERROR: build completion stamp does not match the current artifacts" >&2
			echo "       stamp release: ${STAMP_RELEASE:-<missing>} / compiled: ${release}" >&2
			echo "       stamp commit:  ${STAMP_COMMIT:-<missing>} / current:  ${CUR_COMMIT_STAMP}" >&2
			echo "       stamp config:  ${STAMP_CONFIG:-<missing>} / current:  ${CUR_CONFIG_STAMP}" >&2
			if [ "$bypass" -eq 1 ] && [ "$require_complete" -eq 0 ]; then
				echo "WARNING: stale build stamp accepted via --force-ledger-bypass" >&2
			else
				echo "FATAL: refusing to package stale or mixed build artifacts" >&2
				return 1
			fi
		else
			python3 "$repo/lmi/scripts/payload_manifest.py" verify "$out" "$release" || return 1
			echo "  [OK] Build completion stamp verified"
		fi
	fi
}
