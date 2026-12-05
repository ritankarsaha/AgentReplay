#!/usr/bin/env bash
# Print the body of the changelog section for a version (used as the GitHub Release notes).
# Falls back to [Unreleased] for pre-releases. Fails on an empty section.
#
#   changelog_section.sh X.Y.Z[rcN] [path/to/CHANGELOG.md]
set -euo pipefail

version="${1:?usage: changelog_section.sh <version> [changelog]}"
file="${2:-CHANGELOG.md}"

extract() {
  awk -v want="$1" '
    /^## \[/ { if (on) exit; on = (index($0, "## [" want "]") == 1); next }
    on { print }
  ' "$file"
}

body="$(extract "$version")"
if [[ -z "${body//[[:space:]]/}" && "$version" =~ [a-z] ]]; then
  body="$(extract "Unreleased")"
fi
[[ -n "${body//[[:space:]]/}" ]] || { echo "::error::no changelog entries for $version" >&2; exit 1; }
printf '%s\n' "$body"
