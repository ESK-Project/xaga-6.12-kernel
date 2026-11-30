#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Use actual booted Image BTF, preserving all original Google inputs unchanged."""
from pathlib import Path
import os
import hashlib
import json
import struct
import subprocess

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
GKI = WS / "gki-prebuilts-6.12"
image = (GKI / "kernel-6.12").read_bytes()
symbols = {}
for line in (GKI / "System.map").read_text().splitlines():
    address, kind, name = line.split()
    symbols[name] = int(address, 16)
base = symbols["_text"]
raw = image[symbols["__start_BTF"] - base:symbols["__stop_BTF"] - base]
magic, version, flags, size, types, type_size, strings, string_size = struct.unpack_from("<HBBIIIII", raw)
assert magic == 0xEB9F and version == 1 and size + strings + string_size == len(raw)
btf = CASE / "actual-Image.BTF"
if btf.exists():
    assert btf.read_bytes() == raw
else:
    btf.write_bytes(raw)
carrier = CASE / "gki-external-out/vmlinux-actual-Image-BTF"
assert not carrier.exists()
subprocess.run([WS / "gki-clang-prebuilts/clang-r536225/bin/llvm-objcopy", "--update-section", ".BTF=" + str(btf), GKI / "vmlinux", carrier], check=True)
link = CASE / "gki-external-out/vmlinux"
assert link.is_symlink() and link.resolve() == (GKI / "vmlinux").resolve(), link
# This is an intermediate build-only BTF carrier. Never boot or publish it.
# The original Image, vmlinux, System.map and common source stay unchanged.
link.unlink()
link.symlink_to(carrier.name)
report = {"actual_Image_sha256": hashlib.sha256(image).hexdigest(), "actual_Image_BTF_sha256": hashlib.sha256(raw).hexdigest(), "actual_Image_BTF_bytes": len(raw), "official_downloaded_vmlinux_sha256": hashlib.sha256((GKI / "vmlinux").read_bytes()).hexdigest(), "build_only_BTF_carrier": str(carrier), "official_inputs_unmodified": True, "reason": "Official prebuilt vmlinux BTF differs from the selected boot Image BTF; split module BTF must use the actual running Image base, not the different all-symbols build."}
(CASE / "gki-module-btf-base.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))
