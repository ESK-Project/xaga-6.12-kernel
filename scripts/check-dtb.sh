#!/bin/bash
# Check the normal overlay or a stock DT table against the compatibility base.
set -euo pipefail
WS=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
KBOUT=${KBOUT:-$WS/../out}
DTBDIR=${OUT:-$WS/../out/dtb}
FDTOVERLAY=${FDTOVERLAY:-$KBOUT/scripts/dtc/fdtoverlay}
[ -x "$FDTOVERLAY" ] || FDTOVERLAY=$(command -v "$FDTOVERLAY" || command -v fdtoverlay)
BASE=$DTBDIR/xiaomi_mt6895_common.dtb
OV=$DTBDIR/xaga.dtbo

if [ "${1:-}" = legacy ]; then
    [ "$#" -ge 2 ] || { echo "usage: $0 legacy <stock-dtbo.img|overlay.dtbo> [merge options]" >&2; exit 1; }
    BASE=$DTBDIR/xaga_legacy_compat.dtb
    OV=$2
    shift 2
fi

exec uv run --project "$WS" python "$WS/scripts/dt-compare.py" merge "$BASE" "$OV" --fdtoverlay "$FDTOVERLAY" "$@"
