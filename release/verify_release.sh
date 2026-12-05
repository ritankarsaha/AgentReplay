#!/usr/bin/env bash
# Gate for release.yml: refuse to publish unless the tag, the package version and the
# changelog agree. The "commit is on main" check needs git history and lives in the workflow.
#
#   verify_release.sh vX.Y.Z [repo-root]   -> prints "version=X.Y.Z" and "prerelease=true|false"
set -euo pipefail

tag="${1:?usage: verify_release.sh <tag> [repo-root]}"
root="${2:-.}"

fail() { echo "::error::$*" >&2; exit 1; }

# PEP 440 subset we actually release: X.Y.Z with an optional aN / bN / rcN suffix.
[[ "$tag" =~ ^v([0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?)$ ]] \
  || fail "tag '$tag' is not vX.Y.Z[aN|bN|rcN]"
version="${BASH_REMATCH[1]}"

file_version="$(sed -nE 's/^__version__ *= *"([^"]+)".*/\1/p' "$root/agentreplay/version.py" | head -n1)"
[[ -n "$file_version" ]] || fail "could not read __version__ from agentreplay/version.py"
[[ "$file_version" == "$version" ]] \
  || fail "tag $tag != agentreplay/version.py __version__ '$file_version' (bump the version first)"

prerelease=false
[[ "$version" =~ [a-z] ]] && prerelease=true

# A final release needs its own changelog section; a pre-release may fall back to [Unreleased].
if ! grep -Eq "^## \[$(printf '%s' "$version" | sed 's/\./\\./g')\]" "$root/CHANGELOG.md"; then
  [[ "$prerelease" == true ]] || fail "CHANGELOG.md has no '## [$version]' section"
fi

echo "version=$version"
echo "prerelease=$prerelease"
