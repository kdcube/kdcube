#!/usr/bin/env bash
# Refuse internal work-item labels in this public repository's tracked text.
#
# Item ids from a private tracker (W followed by 2-4 digits, such as W160 or W1052)
# mean nothing to a reader of this repository and point at a place they cannot see.
# Write the plain reason instead. File names are checked too (test_w885_*.py).
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

# Word boundaries spelled out: macOS git's extended regex has no \b.
pattern='(^|[^A-Za-z0-9_])W[0-9]{2,4}([^A-Za-z0-9_]|$)'
name_pattern='(^|[/_])[wW][0-9]{2,4}([_.]|$)'

status=0
if hits=$(git grep -nIE "$pattern" -- . ':!**/node_modules/**' ':!.github/ci/check-item-labels.sh'); then
  echo "Internal work-item labels found; replace each with its plain reason:" >&2
  echo "$hits" >&2
  status=1
fi
if names=$(git ls-files | grep -E "$name_pattern"); then
  echo "File names carrying a work-item label; give them a descriptive name:" >&2
  echo "$names" >&2
  status=1
fi
if [ "$status" -eq 0 ]; then
  echo "No internal work-item labels."
fi
exit "$status"
