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
	if ! LMI_SOURCE_COMMIT="$(git -C "$repo" rev-parse --verify HEAD 2>/dev/null)"; then
		lmi_source_state_error "$bypass" "cannot read kernel source HEAD"
		return "$?"
	fi
	if [ -n "$expected_commit" ] && [ "$LMI_SOURCE_COMMIT" != "$expected_commit" ]; then
		lmi_source_state_error "$bypass" "kernel source HEAD changed during the operation" || return "$?"
	fi
	if ! status="$(git -C "$repo" status --porcelain=v1 --untracked-files=all --ignore-submodules=none)"; then
		lmi_source_state_error "$bypass" "cannot inspect kernel source working tree"
		return "$?"
	fi
	if [ -n "$status" ]; then
		lmi_source_state_error "$bypass" \
			"kernel source tree is dirty (tracked, staged, or untracked files); commit changes or use --force-ledger-bypass for debugging" || return "$?"
	fi
}
