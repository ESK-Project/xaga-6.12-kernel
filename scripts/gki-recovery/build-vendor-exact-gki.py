#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Build vendor C modules against unchanged official GKI generated headers/config."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
SOURCE = WS / "gki-common-6.12"
OUT = CASE / "gki-external-out"
VENDOR = CASE / "gki-module-source/vendor/device_modules"
COMPILER = WS / "gki-clang-prebuilts/clang-r536225/bin"
parser = argparse.ArgumentParser()
parser.add_argument("--target", default=".")
parser.add_argument("--jobs", type=int, default=12)
parser.add_argument("--log-name", default="vendor-exact-gki-build")
parser.add_argument("--recovery-selection", action="store_true")
args = parser.parse_args()
assert args.jobs > 0 and re.fullmatch(r"[A-Za-z0-9_-]+", args.log_name)
target = (VENDOR / args.target).resolve()
assert target.is_relative_to(VENDOR) and target.is_dir()
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip() == "501f58f107abffc12890886764a1be3641742660"

def config(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line.startswith("CONFIG_") and "=" in line)

official = config(CASE / "official-gki.config")
old = config(WS / "kernel-src/out/.config")
assert (OUT / ".config").read_bytes() == (CASE / "official-gki.config").read_bytes()
original_generated_header = (OUT / "include/generated/autoconf.h").read_bytes()
core_symbols = set()
for name in subprocess.check_output(["git", "ls-files", "*Kconfig*"], cwd=SOURCE, text=True).splitlines():
    path = SOURCE / name
    if path.is_file():
        core_symbols.update("CONFIG_" + match for match in re.findall(r"^\s*(?:menuconfig|config)\s+(\w+)", path.read_text(errors="replace"), re.M))
private = {key: value for key, value in old.items() if key not in core_symbols and key not in official}
header = CASE / "vendor-private-config.h"
lines = ["/* Vendor-only options. Official core autoconf.h remains byte-for-byte unchanged. */", "#ifndef XAGA_GKI_VENDOR_PRIVATE_CONFIG_H", "#define XAGA_GKI_VENDOR_PRIVATE_CONFIG_H"]
for key, value in sorted(private.items()):
    lines.append("#define " + (key + "_MODULE" if value == "m" else key) + " " + ("1" if value in ["y", "m"] else value))
lines.append("#endif")
header_content = "\n".join(lines) + "\n"
if not header.exists() or header.read_text() != header_content:
    header.write_text(header_content)

# Only select optional driver objects from common Kconfig. Never override any
# official y/m option or inject common options into C headers.
selectors = set()
for path in VENDOR.rglob("*"):
    if path.is_file() and (path.name == "Kbuild" or path.name.startswith("Makefile")):
        selectors.update(re.findall(r"obj-\$\((CONFIG_\w+)\)", path.read_text(errors="replace")))
select_driver_objects = {key: old[key] for key in selectors & core_symbols & old.keys() if old[key] == "m" and official.get(key) not in ["y", "m"]}
variables = dict(private)
variables.update(select_driver_objects)
# This is directory traversal only, not an autoconf override.
variables["CONFIG_INTERCONNECT_MTK"] = "y"
includes = ["include", "include/uapi", ".", "drivers/misc/mediatek/include", "drivers/gpu/drm/mediatek/mediatek_v2", "drivers/tee/teei/520/common/include", "drivers/interconnect/mediatek", "drivers/misc/mediatek/aee/aed", "drivers/misc/mediatek/hwccf/include", "drivers/misc/mediatek/typec/tcpc", "drivers/misc/mediatek/mtk-interconnect", "drivers/misc/mediatek/mm_monitor", "drivers/misc/mediatek/smi", "drivers/clk/mediatek", "drivers/memory", "drivers/soc/mediatek", "drivers/tee/teei/520/tz_driver/include", "drivers/tee/teei/520/teei_fp"]
# Only vendor-to-vendor protocols and DT constants may precede public headers.
# Core-owned layouts (module/device/UFS/SCSI/DRM/etc.) always use official headers.
overlay = CASE / "vendor-protocol-headers"
overlay.mkdir(exist_ok=True)
protocol_names = ["linux/rpmb.h", "linux/rpmsg/mtk_rpmsg.h", "linux/soc/mediatek/mtk_sip_svc.h", "linux/regulator/mt6315-regulator.h", "soc/mediatek/smi.h", "linux/mfd/mt6357/registers.h", "linux/mfd/mt6358/registers.h", "linux/mfd/mt6359p/registers.h", "linux/platform_data/spi-mt65xx.h"]
protocol_names += [str(p.relative_to(VENDOR / "include")) for p in (VENDOR / "include/dt-bindings").rglob("*.h")]
for name in protocol_names:
    source = VENDOR / "include" / name
    destination = overlay / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        assert destination.resolve() == source.resolve()
    else:
        destination.symlink_to(source)
flat = CASE / "vendor-private-flat-headers"
flat.mkdir(exist_ok=True)
include_dirs = []
for line in (WS / "kernel-src/scripts/vendor-includes.txt").read_text().splitlines():
    if line.startswith("vendor/device_modules/"):
        directory = VENDOR / line.removeprefix("vendor/device_modules/")
        if directory.is_dir():
            include_dirs.append(directory)
for directory in sorted(set(include_dirs), key=lambda p: (len(str(p)), str(p))):
    for source in sorted(directory.glob("*.h")):
        destination = flat / source.name
        if not destination.exists():
            destination.symlink_to(source)
protocol_digest = hashlib.sha256(b"".join(name.encode() + b"\0" + (VENDOR / "include" / name).read_bytes() for name in sorted(protocol_names))).hexdigest()
btf_digest = json.loads((CASE / "gki-module-btf-base.json").read_text())["actual_Image_BTF_sha256"]
flags = ["-DXAGA_GKI_IMAGE_BTF_BASE_" + btf_digest, "-DXAGA_VENDOR_PROTOCOL_SET_" + protocol_digest, "-include", str(header), "-I" + str(flat), "-I" + str(SOURCE / "drivers/ufs/host"), "-I" + str(SOURCE / "drivers/scsi"), "-Wno-error=unused-but-set-variable", "-Wno-error=unused-const-variable", "-Wno-error=unused-function"] + ["-I" + str(VENDOR / name) for name in includes]
command = ["make", "-C", str(SOURCE), "O=" + str(OUT), "M=" + str(target), "ARCH=arm64", "LLVM=" + str(COMPILER) + "/", "CC=" + str(COMPILER / "clang-19"), "DEVICE_MODULES_PATH=" + str(VENDOR), "DEVICE_MODULES_REL_DIR=" + os.path.relpath(VENDOR, SOURCE), "DEVCIE_MODULES_INCLUDE=-I" + str(overlay), "DEVICE_MODULES_INCLUDE=-I" + str(overlay), "MTK_PLATFORM=mt6895", "KCFLAGS=" + shlex.join(flags), "-k", "-j" + str(args.jobs)]
for key, value in sorted(variables.items()):
    command.append(key + "=" + (json.loads(value) if value.startswith(chr(34)) else value))
if args.recovery_selection:
    selection = json.loads((CASE / "gki-object-dependency-audit.json").read_text())
    assert not selection["unresolved_strong_imports"] and not selection["ambiguous_provider_symbols"]
    assert not selection["GKI_core_or_protected_export_ownership_violations"]
    command += ["MODORDER=" + str(CASE / "recovery-vendor.modules.order"), "KBUILD_EXTRA_SYMBOLS=" + str(CASE / "gki-helper-source/Module.symvers")]
command.append("modules")
environment = dict(os.environ)
environment["PATH"] = str(COMPILER) + os.pathsep + environment.get("PATH", "/usr/bin:/bin")
environment["KBUILD_GENDWARFKSYMS_STABLE"] = "1"
record = {"target": str(target), "official_core_configuration_unchanged": True, "private_config_count": len(private), "private_config_header_sha256": hashlib.sha256(header.read_bytes()).hexdigest(), "optional_common_driver_object_selection_make_only": select_driver_objects, "common_config_options_excluded_from_C_overrides": len(core_symbols), "no_old_vendor_Module_symvers_imported": True, "command": command, "KBUILD_GENDWARFKSYMS_STABLE": "1"}
metadata = CASE / (args.log_name + "-inputs.json")
metadata.write_text(json.dumps(record, indent=2) + "\n")
print("PRIVATE_OPTIONS", len(private), "COMMON_DRIVER_OBJECT_SELECTION", json.dumps(select_driver_objects, sort_keys=True), flush=True)
with (CASE / (args.log_name + ".log")).open("w") as log:
    log.write("$ " + shlex.join(command) + "\n")
    log.flush()
    result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT)
    log.write("\n[exit code: " + str(result.returncode) + "]\n")
assert (OUT / ".config").read_bytes() == (CASE / "official-gki.config").read_bytes()
assert (OUT / "include/generated/autoconf.h").read_bytes() == original_generated_header
record["exit_code"] = result.returncode
record["official_core_configuration_and_generated_autoconf_still_unchanged"] = True
metadata.write_text(json.dumps(record, indent=2) + "\n")
print("EXACT_GKI_VENDOR_BUILD_EXIT", result.returncode, flush=True)
sys.exit(result.returncode)
