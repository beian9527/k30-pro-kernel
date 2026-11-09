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
