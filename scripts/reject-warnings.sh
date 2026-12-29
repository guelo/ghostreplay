#!/usr/bin/env bash
#
# Run a command, and fail if it fails or prints a warning.
#
#   scripts/reject-warnings.sh npm run build
#
# The pattern is the one in .githooks/pre-push. React 19 prints its act() warnings with
# no "Warning:" prefix, so they need patterns of their own.

set -euo pipefail

pattern='Warning:|warning:|^\(!\)|not wrapped in act\(|not configured to support act\('

log=$(mktemp)
trap 'rm -f "$log"' EXIT

set +e
"$@" 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
set -e
((status == 0)) || exit "$status"

# Vite and Vitest colour their output when CI is set, and a colour code before "(!)"
# would hide it from the anchored pattern. The C locale, because in a UTF-8 one macOS sed
# stops at a byte that is not valid UTF-8. grep exits 1 when it finds nothing; any other
# failure here must fail the gate, not pass as "no warnings".
export LC_ALL=C
offenders=$(sed $'s/\033\\[[0-9;]*m//g' "$log" | { grep -E "$pattern" || (($? == 1)); } | sort -u)
if [[ -n $offenders ]]; then
  printf '\nThe command succeeded but printed warnings, which fail the gate:\n%s\n' "$offenders" >&2
  exit 1
fi
