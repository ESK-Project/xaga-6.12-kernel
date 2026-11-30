#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Build actual optional SoC helpers from the exact common source, without GKI core changes."""
from pathlib import Path
import hashlib
import json
import os
import shlex
import subprocess
import tarfile
import sys
CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
SOURCE = WS / "gki-common-6.12"
OUT = CASE / "gki-external-out"
MODULES = CASE / "gki-helper-source"
COMPILER = WS / "gki-clang-prebuilts/clang-r536225/bin"
paths = ["drivers/phy/mediatek", "drivers/usb/phy", "drivers/usb/mtu3", "drivers/reset", "drivers/iio", "drivers/gpu/drm/drm_gem_dma_helper.c", "drivers/gpu/drm/drm_fb_dma_helper.c"]
if not MODULES.exists():
    MODULES.mkdir()
    process = subprocess.Popen(["git", "archive", "HEAD", *paths], cwd=SOURCE, stdout=subprocess.PIPE)
    with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
        archive.extractall(MODULES, filter="data")
    assert process.wait() == 0
    (MODULES / "Kbuild").write_text("""# Optional drivers only; all core headers and config are the exact official GKI.
obj-m += drivers/phy/mediatek/phy-mtk-ufs.o
obj-m += drivers/phy/mediatek/phy-mtk-xsphy.o
obj-m += drivers/usb/phy/phy-generic.o
obj-m += drivers/reset/reset-ti-syscon.o
obj-m += drivers/iio/buffer/kfifo_buf.o
obj-m += drivers/iio/buffer/industrialio-triggered-buffer.o
obj-m += drm_dma_helper.o
drm_dma_helper-y := drivers/gpu/drm/drm_gem_dma_helper.o drivers/gpu/drm/drm_fb_dma_helper.o
obj-m += drivers/usb/mtu3/
""")
local_options = {"CONFIG_NOP_USB_XCEIV": "m", "CONFIG_PHY_MTK_UFS": "m", "CONFIG_PHY_MTK_XSPHY": "m", "CONFIG_RESET_TI_SYSCON": "m", "CONFIG_IIO_KFIFO_BUF": "m", "CONFIG_IIO_TRIGGERED_BUFFER": "m", "CONFIG_DRM_GEM_DMA_HELPER": "m", "CONFIG_USB_MTU3": "m", "CONFIG_USB_MTU3_DUAL_ROLE": "y", "CONFIG_USB_MTU3_DEBUG": "y"}
flags = ["-D" + name + ("_MODULE=1" if value == "m" else "=1") for name, value in local_options.items()]
flags += ["-DXAGA_GKI_IMAGE_BTF_BASE_" + json.loads((CASE / "gki-module-btf-base.json").read_text())["actual_Image_BTF_sha256"]]
command = ["make", "-C", str(SOURCE), "O=" + str(OUT), "M=" + str(MODULES), "ARCH=arm64", "LLVM=" + str(COMPILER) + "/", "CC=" + str(COMPILER / "clang-19"), "KCFLAGS=" + shlex.join(flags), "-k", "-j12", *[name + "=" + value for name, value in local_options.items()], "modules"]
inputs = {"source_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip(), "source_paths": paths, "local_optional_driver_options_only": local_options, "official_generated_core_headers_unchanged": True, "command": command}
(CASE / "gki-helper-build-inputs.json").write_text(json.dumps(inputs, indent=2) + "\n")
environment = dict(os.environ)
environment["PATH"] = str(COMPILER) + os.pathsep + environment.get("PATH", "/usr/bin:/bin")
environment["KBUILD_GENDWARFKSYMS_STABLE"] = "1"
with (CASE / "gki-helper-build.log").open("w") as log:
    log.write("$ " + shlex.join(command) + "\n")
    log.flush()
    result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT)
    log.write("\n[exit code: " + str(result.returncode) + "]\n")
assert (OUT / ".config").read_bytes() == (CASE / "official-gki.config").read_bytes()
print("GKI_HELPER_BUILD_EXIT", result.returncode, flush=True)
sys.exit(result.returncode)
