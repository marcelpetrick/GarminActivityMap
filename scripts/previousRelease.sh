#!/usr/bin/env bash
# Print the tag of the latest published release before a commit. The published
# tags come from standard input; without a match, the latest version tag is used.
set -euo pipefail

commit="${1:?usage: previousRelease.sh COMMIT < published-tags}"

latest_tag() {
  git describe --tags --abbrev=0 "$@" "${commit}^" 2>/dev/null
}

published=()
while read -r tag; do
  published+=(--match "$tag")
done

if [ "${#published[@]}" -gt 0 ] && latest_tag "${published[@]}"; then
  exit 0
fi
latest_tag --match 'v*' || true
