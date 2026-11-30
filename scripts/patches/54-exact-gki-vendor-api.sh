#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# XAGA-PORT: exact-gki-vendor-api
# Apply the exact public-KMI, CFI and build fixes validated with Google GKI.
# Keep the already tested vendor bytes unchanged; git checks every hunk.
set -euo pipefail
WS=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PATCH="$WS/scripts/patches/54-exact-gki-vendor-api.patch"
case "${1:-}" in
  ""|--check) ;;
  *) echo "Usage: $0 [--check]" >&2; exit 2 ;;
esac
if git -C "$WS" apply --reverse --check "$PATCH" 2>/dev/null; then
  echo "XAGA-PORT: exact-gki-vendor-api 已打过补丁"
  exit 0
fi
if [ "${1:-}" = --check ]; then
  echo "XAGA-PORT: exact-gki-vendor-api 未完整应用" >&2
  exit 1
fi
git -C "$WS" apply --check "$PATCH"
git -C "$WS" apply "$PATCH"
echo "XAGA-PORT: exact-gki-vendor-api 已应用"
