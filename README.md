# Xaga Linux 6.12 kernel port (Redmi Note 11T Pro / MT6895)

This repository ports the Xiaomi Redmi Note 11T Pro kernel from Linux **5.10** to Linux **6.12**. The device is codenamed **xaga** and uses the **MediaTek MT6895 / Dimensity 8100** SoC. The project builds an Android GKI-style kernel (`Image` and modules) and device tree (base `dtb` and xaga `dtbo` overlay).

On 2026-11-22, fixes based on a device's `console-ramoops-0` addressed DSI MMIO before power-on, PMIF clock error handling and a UFS supplier bypass, and restored the tinysys SCMI and mailbox implementations. See [hardware boot fixes](docs/13-hardware-boot-fixes.md) for patches 10–14, validation results and device retest items. Booting after those fixes had not yet been verified.

> **Project status: builds are available, boot is unverified.**
> The kernel `Image` (39.5 MB), 164 kernel modules and device trees can be built, and the device tree symbol checks pass. Booting on hardware has not yet been verified, and key display, touch and charging drivers are still being ported. See [current status and known limitations](#current-status-and-known-limitations). This repository is not a finished kernel ready to flash.

## Hardware and device names

| Item | Details |
|---|---|
| Product | Redmi Note 11T Pro / 11T Pro+ |
| Codename | **xaga** |
| SoC | MediaTek **MT6895** (Dimensity 8100), ARM64 (arm64 / aarch64) |
| Common platform base | MTK `mt6895` / Xiaomi `xiaomi_mt6895_common` |
| Panels | L16_42_02_0A (tianma) / L16_36_02_0B (csot), dual-panel DSI `dsi0`, DSC VDO |
| Touch | Novatek **NT36672E**, SPI2 (IRQ GPIO135) |
| Charging | sc8551 / sc8561 / ln8000 charge pumps, bq28z610 fuel gauge |
| Audio | TFA9874 amplifier and MTK `afe` / `sound` |
| System layout | Android GKI kernel with vendor modules in `vendor_boot` / `vendor_dlkm` rather than built in |

The device tree follows the MTK and Xiaomi 6.12 layout with a platform base `dtb` and board `dtbo` overlay. `xaga.dtbo` uses `/plugin/;` and is applied to `xiaomi_mt6895_common.dtb`.

## Sources and licensing

| Role | Source | Version / branch |
|---|---|---|
| Porting baseline | xaga Linux 5.10 (`XagaForge/android_kernel_xiaomi_mt6895`) | **5.10.269** |
| Target kernel | Linux **6.12.38**, AOSP ACK `android16-6.12`, **KMI gen5** | 6.12.38 |
| Reference kernel and vendor modules | MiCode `bsp-prague-w-oss` repositories `Xiaomi_Kernel_OpenSource`, `MTK_kernel_device_modules` and `MTK_kernel_modules` | Xiaomi K90 Max (**prague**, MT6993) |

The kernel core and vendor device modules come from the prague 6.12 OSS trees. Xaga board differences, including device trees, configuration fragments and some drivers, are ported from the 5.10 baseline. The device tree uses the 6.12 `xiaomi_mt6895_common` base and an overlay for xaga differences.

See [LICENSE](LICENSE) and [NOTICE](NOTICE) for licensing details.

- The kernel core uses **GPL-2.0 WITH Linux-syscall-note**, consistent with `kernel/COPYING`.
- Vendor device modules and external modules follow their individual SPDX headers. Most use `GPL-2.0`. Some use `GPL-2.0-only`, `GPL-2.0-only OR BSD-3-Clause`, `BSD-2-Clause`, `GPL-2.0 OR MIT` or other permissive or dual licenses.
- This repository is a derivative work of those projects and is not an official Xiaomi, MediaTek or AOSP release.

## Source layout

The kernel core lives in `kernel/`, MTK vendor device modules live in `vendor/device_modules/`, and xaga device tree sources live in `dtbo/`. The source reorganization changed paths without changing their origins or porting content. Project files such as `scripts/`, `docs/` and `initramfs/` remain at the root. `dtbo/` contains DTS and DTSI source files. Generated DTBs and DTBOs go into the build output directory.

| Directory | Contents |
|---|---|
| `dtbo/` | Device tree sources moved from the vendor tree's `arch/arm64/boot/dts/`, including `dtbo/mediatek/xaga.dts` |
| `kernel/` | GKI kernel core from ACK `android16-6.12` / 6.12.38 |
| `vendor/` | MTK device modules in `vendor/device_modules/` and external modules in `vendor/mediatek/kernel_modules/` |

Use `scripts/dtb.sh` to build device trees. The `dtbo/` source tree is separate from `out/` or a separately configured DT output directory.

## Repository structure

| Path | Contents |
|---|---|
| `kernel/` | GKI kernel core from ACK `android16-6.12` / 6.12.38 |
| `vendor/device_modules/` | MTK vendor device modules |
| `dtbo/mediatek/` | Xaga DTS and DTSI sources moved from the vendor device module tree |
| `vendor/mediatek/kernel_modules/` | External kernel modules, including connectivity, connfem, GPU, mtkcam, fpsgo and met_drv. The full build does not yet include all of them. |
| `vendor_firmware/` | Original MT6895 TEE, GZ, SSPM, MCUPM and PI firmware for bring-up. These files are not GPL and must not be commercially redistributed. |
| `scripts/` | Build scripts, configuration mapping and porting patches |
| `scripts/build.sh` | Build entry point with env, wire-check, defconfig, kernel, vendor, install, dtb and clean targets |
| `scripts/dtb.sh` | Builds the base DTB and `xaga.dtbo`, processing vendor DTS sources outside kbuild |
| `scripts/check-dtb.sh` | Checks overlay symbols and fixups, then tries an `fdtoverlay` merge |
| `scripts/port-config.py` | Maps 5.10 configuration symbols to 6.12 and produces `mt6895_overlay.config`, `xaga.config` and `unmapped.txt` |
| `scripts/config-map.txt` | Manual 5.10 to 6.12 configuration symbol mapping |
| `scripts/patches/` | Numbered, idempotent porting patch scripts. See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions. |
| `docs/` | Porting and build records. See the [documentation index](docs/README.md). |
| `initramfs/` | Xaga bring-up initramfs source and notes |

Xaga device tree files in `dtbo/mediatek/` include `xaga.dts`, `xaga-mt6895.dtsi`, `xaga-mt6895-common.dtsi`, `xaga-mt6895-root.dtsi`, `xaga-mt6895-thermal.dtsi`, `xaga-mt6895-touch.dtsi`, `xiaomi-mt6895-xaga-display.dtsi`, `xaga_mt6895_camera_v4l2.dtsi` and `cust_xaga.dtsi`.

See [Xaga legacy DTBO](docs/12-legacy-dtbo.md) to build and validate the 6.12 base DTB for the original 5.10 overlay.

## Quick start

### Dependencies

- **AOSP clang r536225** (clang 19.0.1). The previously hardcoded default path was `/home/zhaoqing412/pt/xaga6-12/prebuilts/clang/host/linux-x86/clang-r536225`. Set `CLANG=` for your machine.
- `bash`, GNU `make`, `python3`, `dtc` and `fdtoverlay`. The device tree scripts prefer the kernel-built tools in `out/scripts/dtc/`.
- Approximately 6 GB of disk space, including approximately 2.2 GB for `out/`, and enough memory for `-j$(nproc)`.

### Build steps

```bash
# 0) Set the clang location and optionally the output directory.
export CLANG=/path/to/prebuilts/clang/host/linux-x86/clang-r536225
export OUT=$PWD/out          # build.sh default
# export JOBS=16             # defaults to $(nproc)
# export MTK_PLATFORM=mt6895 # defaults to mt6895

# 1) Check build wiring and prerequisites without compiling.
./scripts/build.sh wire-check

# 2) Generate .config from gki_defconfig, mgk_64_k612_defconfig,
#    mt6895_overlay.config, xaga.config, sign.config and xaga_bringup.config.
./scripts/build.sh defconfig

# 3) Build the kernel Image and modules, including out/Module.symvers.
./scripts/build.sh kernel

# 4) Build vendor device modules in two passes to resolve internal symbols.
./scripts/build.sh vendor

# 5) Collect and sort modules into vendor_boot and vendor_dlkm staging.
./scripts/build.sh install

# 6) Build xiaomi_mt6895_common.dtb and xaga.dtbo.
./scripts/build.sh dtb
# Check symbols and merge the overlay.
./scripts/check-dtb.sh
```

The steps have dependencies.

1. `wire-check` checks clang, `kernel/arch/arm64/configs/gki_defconfig`, the vendor `Kconfig.ext`, `Makefile.include.ddk`, `Makefile` and `include`, `merge_config.sh`, `out/scripts/dtc/dtc` and four porting patches.
2. `vendor` and `install` require `out/Module.symvers` from the kernel build.
3. `dtb` prefers `out/scripts/dtc/dtc` from the kernel build and falls back to the system `dtc`.

Other targets include `./scripts/build.sh env` to print build variables, `./scripts/build.sh all` for kernel and vendor builds, and `./scripts/build.sh clean` to clear `out/` and intermediate files in both trees.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `CLANG` | `<abs>/prebuilts/clang/host/linux-x86/clang-r536225` | Toolchain root |
| `OUT` (`build.sh`) | `<repo>/out` | Kernel and vendor build output |
| `JOBS` | `nproc` | Parallel jobs |
| `MTK_PLATFORM` | `mt6895` | Vendor Makefile include paths. 6.12 no longer has `CONFIG_MTK_PLATFORM`. |
| `KBOUT` | `<repo>/../out` | Location where `dtb.sh` and `check-dtb.sh` look for `dtc` and `fdtoverlay` |
| `OUT` (`dtb.sh`) | `<repo>/../out/dtb` | Device tree output |

`build.sh` and `dtb.sh` use separate `OUT` defaults. Set `OUT` explicitly to use the same directory.

## Build outputs

| Output | Default path | Details |
|---|---|---|
| Merged configuration | `out/.config` | `gki_defconfig` and five configuration fragments |
| Kernel image | `out/arch/arm64/boot/Image` | Approximately **39.5 MB** (39,561,728 bytes) |
| Kernel modules | `out/**/*.ko` | **164** modules, zero build errors |
| Vendor modules | `vendor/device_modules/**/*.ko` | Built inside the source tree, consistent with the MTK build, including `drivers/power/mca/*.ko` and `drivers/regulator/wl28681c.ko` |
| First-stage modules | `out/staging/vendor_boot/` | Critical drivers sorted by `install` for the vendor_boot ramdisk |
| Second-stage modules | `out/staging/vendor_dlkm/` | Remaining modules sorted by `install` for vendor_dlkm |
| Base device tree | `../out/dtb/xiaomi_mt6895_common.dtb` | Approximately 336 KB |
| Xaga overlay | `../out/dtb/xaga.dtbo` | Approximately 84 KB, `/plugin/` overlay |

`scripts/check-dtb.sh` prints symbol statistics and tries an `fdtoverlay` merge. All overlay fixups currently resolve against the base `__symbols__`, with zero unresolved fixups.

## Current status and known limitations

**Available**

- The device tree port builds a base DTB and `xaga.dtbo`. Symbol and fixup checks report no missing symbols, and the `fdtoverlay` merge succeeds.
- `scripts/build.sh` provides a reproducible build pipeline. Patches `scripts/patches/01`–`27` cover issues including two-pass vendor symbol resolution, vendor include ordering, global `-Wno-error` and display module build rules.
- The build produces a 39.5 MB kernel `Image` and 164 kernel modules.

**Limitations and outstanding work**

- **Boot is unverified.** There is no device boot log establishing that the kernel works.
- The `mediatek-drm.ko` build rule is restored by patch 07. Three questions remain around internal symbols required by `mtk_drm_debugfs.o`, duplicate definitions in the old and new `mtk_dp_intf` implementations, and potential conflicts between the `mediatek_v2/v1/` subtree and v2.
- Touch requires a Novatek **SPI** driver. The repository's `drivers/input/touchscreen/NT36672C/` is the I2C variant, and SPI adaptation is in progress.
- Device tree nodes exist for the L16_42_02_0A and L16_36_02_0B panels, sc8551 / sc8561 / ln8000 charge pumps, `xagapro_charger`, `xagapro_PCM`, `gate_ic` (KTZ8863A) and aw8697 haptics. Corresponding drivers are still missing. See section 5 of [the device tree port](docs/02-dt-port.md).
- The complete build does not yet include all modules under `vendor/mediatek/kernel_modules/`, including connectivity, GPU, mtkcam and fpsgo.
- Packaging scripts for `dtbo.img`, `boot`, `vendor_boot` and `vendor_dlkm` are still being completed. `scripts/mkdtimg.py` is a Python fallback implementation of `mkdtimg`.
- Configuration cleanup remains. `vendor/device_modules/kernel/configs/unmapped.txt`, generated by `scripts/port-config.py`, contains symbols absent from 6.12 that need manual decisions.
- The build uses global `-Wno-error` to accommodate warnings from clang 19 on vendor code.
- The directory reorganization supports this repository's make-based build scripts. Many upstream Bazel and Kleaf labels in `vendor/device_modules` and `vendor/mediatek` still use the old `kernel_device_modules-6.12` package name and need separate adaptation.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for commit messages, patch scripts and directory conventions. See [docs/README.md](docs/README.md) for the documentation index.

## Credits and sources

- **Linux kernel** — <https://kernel.org>, v6.12.38. Copyright belongs to Linus Torvalds and all contributors.
- **AOSP Android Common Kernel** — `android16-6.12`, KMI gen5. <https://android.googlesource.com/kernel/common/>
- **Xiaomi MiCode open-source kernel** — prague / K90 Max, `bsp-prague-w-oss`.
  - <https://github.com/MiCode/Xiaomi_Kernel_OpenSource>
  - <https://github.com/MiCode/MTK_kernel_device_modules>
  - <https://github.com/MiCode/MTK_kernel_modules>
- **MediaTek** — vendor device modules and platform code, `Copyright (C) MediaTek Inc.`
- **XagaForge 5.10 baseline** — xaga / MT6895. <https://github.com/XagaForge/android_kernel_xiaomi_mt6895>
- All contributors and community maintainers of those projects.

This repository's device tree overlays, configuration fragments, build scripts and patch scripts build on that work. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for copyright and licensing.

## License

- Kernel and vendor code use **GPL-2.0** (`GPL-2.0 WITH Linux-syscall-note`), subject to each file's SPDX header. See [LICENSE](LICENSE).
- See [NOTICE](NOTICE) for upstream sources, copyright ownership and this repository's derivative-work status.

This project is not affiliated with Xiaomi, MediaTek or Google. Trademarks belong to their respective owners.
