#!/bin/bash
# ---------------------------------------------------------------------------
# build-all.sh — one-shot build + package for xaga (Redmi Note 11T Pro, MT6895)
#
# Read-only with respect to the source tree: this script only runs make/scripts
# and writes into OUT (default <repo>/out).  It never edits sources, never
# applies patches.  The tree is expected to be in its final state already
# (the patches in scripts/patches/ are applied and committed in git).
#
# Produces the four flashable images:
#
#   boot.img         kernel (gzip -n) + our initramfs (busybox/adbd + modules)
#   vendor_boot.img  STOCK vendor_boot as skeleton (ramdisk/cmdline/bootconfig
#                    kept byte-identical) + OUR base DTB in the dtb slot
#   dtbo.img         xaga.dtbo overlay (page size 4096, like the stock image)
#   vendor_dlkm.img  second-stage modules (EROFS)
#
# Usage:
#   ./build-all.sh                 # full build + package
#   SKIP_VENDOR=1 ./build-all.sh   # skip the (slow) vendor module build
#   SKIP_KERNEL=1 ./build-all.sh   # packaging only
#   STOCK_VBOOT=/path/vendor_boot.img ./build-all.sh
#   STOCK_VBOOT=/path/vendor_boot.img STOCK_BOOT=/path/boot.img ./build-all.sh legacy
#
# Environment:
#   CLANG          toolchain root           (default /usr = host clang)
#   JOBS           parallel make jobs       (default nproc)
#   STOCK_VBOOT    stock vendor_boot image  (default ../hw/xagapro/vendor_boot_a.orig.img)
#   VENDOR_CMDLINE vendor_boot cmdline      (default: stock + console=tty0 ignore_loglevel)
#   OUT            kernel build dir         (default <repo>/out)
#   IMAGES_OUT     image output dir         (default <repo>/out/images)
# ---------------------------------------------------------------------------
set -euo pipefail

WS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$WS"

export CLANG=${CLANG:-/usr}
export JOBS=${JOBS:-$(nproc)}
OUT=${OUT:-$WS/out}
STOCK_VBOOT=${STOCK_VBOOT:-$WS/../hw/xagapro/vendor_boot_a.orig.img}

say() {
    printf '\n\033[1;36m== %s\033[0m\n' "$*"
}

ok() {
    printf '\033[1;32m   OK\033[0m %s\n' "$*"
}

die() {
    printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2
    exit 1
}

build_kernel() {
    if [ "${SKIP_KERNEL:-0}" != "1" ]; then
        say "1/8 kernel defconfig (gki + mgk + mt6895 + xaga + sign + bringup)"
        ./scripts/build.sh defconfig >/dev/null
        ok "$(grep -c '=y$' "$OUT/.config") =y / $(grep -c '=m$' "$OUT/.config") =m"

        # --- 2. kernel -------------------------------------------------------------
        say "2/8 kernel Image + in-tree modules"
        ./scripts/build.sh kernel
        ok "Image $(stat -c%s "$OUT/arch/arm64/boot/Image" 2>/dev/null || echo '?') bytes"
    else
        say "1-2/8 kernel: skipped (SKIP_KERNEL=1)"
    fi
}

report_layers() {
    local layers=$1
    local first_stage second_stage

    first_stage=$(wc -l < "$layers/stage1.names")
    second_stage=$(wc -l < "$layers/stage2.names")
    ok "stage1 $first_stage / stage2 $second_stage modules"
}

report_images() {
    local image path size digest

    say "8/8 outputs in $IMAGES_OUT"
    printf '   %-18s %12s  %s\n' image bytes sha256
    for image in "$@"; do
        path=$IMAGES_OUT/$image
        if [ ! -f "$path" ]; then
            continue
        fi
        size=$(stat -c%s "$path")
        digest=$(sha256sum "$path" | cut -c1-16)
        printf '   %-18s %12s  %s\n' "$image" "$size" "$digest"
    done
}

verify_legacy_module_versions() (
    local release=$1
    local check_root module_dir module log

    check_root=$(mktemp -d "$IMAGES_OUT/module-check.XXXXXX")
    trap 'rm -rf "$check_root"' EXIT
    module_dir=$check_root/lib/modules/$release
    log=$IMAGES_OUT/module-versions.log

    mkdir -p "$module_dir/extra"
    cp "$OUT"/modules.builtin* "$OUT/modules.order" "$module_dir/"
    while IFS= read -r module; do
        ln -s "$module" "$module_dir/extra/"
    done < <(cat "$LAYERS/stage1.files" "$LAYERS/stage2.files")

    depmod -n -e -E "$OUT/Module.symvers" -b "$check_root" "$release" \
        >/dev/null 2>"$log"
    if [ -s "$log" ]; then
        cat "$log" >&2
        die "Module ABI check failed"
    fi
)

build_legacy_vendor_modules() {
    local dir
    local -a module_dirs=(
        drivers/spi
        drivers/tee/teei/520
        drivers/misc/mediatek/geniezone
        drivers/misc/mediatek/trusted_mem
        drivers/misc/mediatek/cmdq/mailbox
        drivers/dma-buf/heaps
    )

    MAKEFLAGS="${MAKEFLAGS:-} DEVICE_MODULES_FOLDER=$WS/vendor/device_modules" \
        ./scripts/build.sh vendor
    for dir in "${module_dirs[@]}"; do
        ./scripts/build-vendor-one.sh "$dir"
    done
    # Refresh GenieZone's imported CRCs after trusted_mem exports are built.
    ./scripts/build-vendor-one.sh drivers/misc/mediatek/geniezone
}

build_legacy() {
    local release_file release boot_work dtb

    export OUT
    export IMAGES_OUT=${IMAGES_OUT:-$OUT/images/legacy}
    export LAYERS=${LAYERS:-$IMAGES_OUT/layers}
    export POOL=$OUT/vb-modules

    if [ ! -f "$STOCK_VBOOT" ]; then
        die "Legacy packaging requires STOCK_VBOOT=/path/vendor_boot.img"
    fi
    if [ -z "${BOOT_RAMDISK:-}" ]; then
        STOCK_BOOT=${STOCK_BOOT:-$(dirname "$STOCK_VBOOT")/boot.img}
        if [ ! -f "$STOCK_BOOT" ]; then
            die "Legacy packaging requires STOCK_BOOT or BOOT_RAMDISK"
        fi
    fi

    mkdir -p "$IMAGES_OUT"
    build_kernel

    if [ "${SKIP_VENDOR:-0}" != 1 ]; then
        say "3/8 vendor modules"
        build_legacy_vendor_modules
        ok "vendor build done"
    else
        say "3/8 vendor modules: skipped (SKIP_VENDOR=1)"
    fi

    say "4/8 module pool + first/second stage split"
    release_file=$OUT/include/config/kernel.release
    release=$(cat "$release_file")
    case "$release" in
        6.12|6.12.*|6.12-*)
            ;;
        *)
            die "Expected 6.12 kernel release in $release_file"
            ;;
    esac
    MODULE_OUT="$OUT" MODULE_RELEASE="$release" ./scripts/refresh-pool.sh
    if [ "${SKIP_VENDOR:-0}" != 1 ]; then
        ./scripts/build-gpu.sh
        ./scripts/build-nfc.sh
    fi
    ./scripts/pack-all.sh layers
    ./scripts/pack-all.sh verify
    verify_legacy_module_versions "$release"
    report_layers "$LAYERS"

    say "5/8 stock GKI boot ramdisk"
    if [ -z "${BOOT_RAMDISK:-}" ]; then
        boot_work=$IMAGES_OUT/work/stock-boot
        "${UNPACK_BOOTIMG:-unpack_bootimg}" --boot_img "$STOCK_BOOT" --out "$boot_work" >/dev/null
        BOOT_RAMDISK=$boot_work/ramdisk
    fi
    if [ ! -s "$BOOT_RAMDISK" ]; then
        die "Missing GKI ramdisk: $BOOT_RAMDISK"
    fi
    ok "$BOOT_RAMDISK $(stat -c%s "$BOOT_RAMDISK") bytes"

    say "6/8 device tree (legacy base DTB)"
    KBOUT="$OUT" OUT="$OUT/dtb" ./scripts/dtb.sh legacy
    dtb=$OUT/dtb/xaga_legacy_compat.dtb

    say "7/8 pack images"
    BOOT_RAMDISK="$BOOT_RAMDISK" ./scripts/pack-all.sh boot >/dev/null
    ok "boot.img $(stat -c%s "$IMAGES_OUT/boot.img") bytes"

    NM="${NM:-$CLANG/bin/llvm-nm}" ./scripts/pack-vendor-boot-xaga.sh legacy \
        "$STOCK_VBOOT" "$dtb" "$LAYERS/stage1.files" "$release_file" \
        "$IMAGES_OUT/vendor_boot.img"
    ok "vendor_boot.img $(stat -c%s "$IMAGES_OUT/vendor_boot.img") bytes"

    ./scripts/pack-all.sh vendor_dlkm
    ok "vendor_dlkm.img $(stat -c%s "$IMAGES_OUT/vendor_dlkm.img") bytes"
    report_images boot.img vendor_boot.img vendor_dlkm.img
}

if [ ! -x "$CLANG/bin/clang" ]; then
    die "no clang at $CLANG/bin/clang (set CLANG=...)"
fi

if [ "${1:-}" = legacy ]; then
    build_legacy
    exit 0
fi

IMAGES_OUT=${IMAGES_OUT:-$OUT/images}
VBOOT_WORK=${VBOOT_WORK:-$IMAGES_OUT/work/vboot-stock}
mkdir -p "$IMAGES_OUT"
build_kernel

say "3/8 vendor modules (vendor/device_modules, two passes)"
if [ "${SKIP_VENDOR:-0}" != 1 ]; then
    ./scripts/build.sh vendor
    ok "vendor build done"
else
    say "vendor modules: skipped (SKIP_VENDOR=1)"
fi

say "4/8 module pool + first/second stage split"
./scripts/refresh-pool.sh
./scripts/pack-all.sh layers
report_layers "${LAYERS:-$IMAGES_OUT/layers}"

say "5/8 initramfs (init + busybox/adbd + modules)"
make -C initramfs
BOOT_RAMDISK=$WS/initramfs/initramfs.cpio.lz4
ok "$BOOT_RAMDISK $(stat -c%s "$BOOT_RAMDISK") bytes"

say "6/8 device tree (base dtb + xaga.dtbo) + overlay check"
./scripts/dtb.sh all >/dev/null
./scripts/check-dtb.sh | tail -3
ok "dtb $(stat -c%s ../out/dtb/xiaomi_mt6895_common.dtb) / dtbo $(stat -c%s ../out/dtb/xaga.dtbo) bytes"

say "7/8 pack images"
BOOT_RAMDISK="$BOOT_RAMDISK" ./scripts/pack-all.sh boot >/dev/null
ok "boot.img $(stat -c%s "$IMAGES_OUT/boot.img") bytes"

if [ -f "$STOCK_VBOOT" ]; then
    ./scripts/pack-vendor-boot-xaga.sh extract "$STOCK_VBOOT" "$VBOOT_WORK" >/dev/null
    VENDOR_CMDLINE=${VENDOR_CMDLINE:-"$(cat "$VBOOT_WORK/cmdline.txt") console=tty0 ignore_loglevel"}
    ./scripts/pack-vendor-boot-xaga.sh pack \
        -o "$IMAGES_OUT/vendor_boot.img" \
        --dtb "$WS/../out/dtb/xiaomi_mt6895_common.dtb" \
        --ramdisk "$VBOOT_WORK/vendor_ramdisk.lz4" \
        --bootconfig "$VBOOT_WORK/bootconfig.bin" \
        --cmdline "$VENDOR_CMDLINE" >/dev/null
    ok "vendor_boot.img $(stat -c%s "$IMAGES_OUT/vendor_boot.img") bytes"
else
    echo "   WARN: STOCK_VBOOT=$STOCK_VBOOT not found, skipping vendor_boot"
fi

DTB_TABLE_PAGE=4096 ./scripts/pack-all.sh dtbo >/dev/null
ok "dtbo.img $(stat -c%s "$IMAGES_OUT/dtbo.img") bytes"

./scripts/pack-all.sh vendor_dlkm >/dev/null 2>&1 || true
if [ -f "$IMAGES_OUT/vendor_dlkm.img" ]; then
    ok "vendor_dlkm.img $(stat -c%s "$IMAGES_OUT/vendor_dlkm.img") bytes"
fi

report_images boot.img vendor_boot.img dtbo.img vendor_dlkm.img

cat <<EOF

Next:
  # flash (device in fastboot)
  fastboot flash boot        $IMAGES_OUT/boot.img
  fastboot flash vendor_boot $IMAGES_OUT/vendor_boot.img
  fastboot flash dtbo        $IMAGES_OUT/dtbo.img
  fastboot reboot

  # bring-up log lives in vendor_boot_b (slot B, unused while booting A):
  #   init trace   @ offset 0
  #   kernel log   @ offset 32 MiB (whole 1 MiB ring)
  python3 $WS/../hw/xagapro/parse-vbootb-trace.py <readback-file>
EOF
