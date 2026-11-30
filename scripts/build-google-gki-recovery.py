#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Build and audit the Xaga Recovery closure against one unchanged official GKI."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

GKI_REVISION = "501f58f107abffc12890886764a1be3641742660"
IMAGE_SHA256 = "77bf0848e2a8d6bf76fadafd8386c608f63f87681adb2c63af41906fa73d7304"
SCRIPTS = Path(__file__).with_name("gki-recovery")
STAGES = ["audit", "prepare", "helpers", "collect", "select", "link", "images", "disk"]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[2])
parser.add_argument("--case", type=Path, required=True, help="Isolated output and immutable seed-input directory")
parser.add_argument("--seed-from", type=Path, help="Copy small frozen inputs into a fresh case; never copy old target objects")
parser.add_argument("--rom-images", type=Path, help="Extracted OS2.0.12.0.ULOCNXM/images")
parser.add_argument("--base-images", type=Path, help="Frozen matching 6.12 DTB/container, DRM Recovery and vendor_dlkm metadata")
parser.add_argument("--base-disk", type=Path, help="Validated sparse LUA2/LP baseline for the QEMU fixture")
parser.add_argument("--dtbo", type=Path, help="Matching 6.12 feature DTBO")
parser.add_argument("--stage", choices=["check", "all", *STAGES], default="check")
parser.add_argument("--jobs", type=int, default=12)
parser.add_argument("--images", default="recovery-gki-images")
parser.add_argument("--disk-output", default="google-gki-recovery")
parser.add_argument("--recovery-userspace", choices=["skyward", "original-rom"], default="skyward")
args = parser.parse_args()
assert args.jobs > 0
workspace, case = args.workspace.resolve(), args.case.resolve()
assert case != workspace and case != workspace / "kernel-src"
case.mkdir(parents=True, exist_ok=True)

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

if args.seed_from:
    seed = args.seed_from.resolve()
    assert seed != case
    for name in ["official-gki.config", "official-kheaders.tar.xz",
                 "old-recovery-module-load.json", "firmware/gpt.json",
                 "super-lpmetadata.json"]:
        source, target = seed / name, case / name
        assert source.is_file(), source
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            assert digest(target) == digest(source), target
        else:
            shutil.copyfile(source, target)

image = workspace / "gki-prebuilts-6.12/kernel-6.12"
assert digest(image) == IMAGE_SHA256, "Wrong official GKI Image"
common = workspace / "gki-common-6.12"
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=common, text=True).strip() == GKI_REVISION
assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=common)
compiler = workspace / "gki-clang-prebuilts/clang-r536225/bin/clang-19"
assert compiler.is_file(), compiler
for name in ["official-gki.config", "official-kheaders.tar.xz", "old-recovery-module-load.json"]:
    assert (case / name).is_file(), case / name

environment = dict(os.environ)
environment.update({"XAGA_GKI_WORKSPACE": str(workspace), "XAGA_GKI_CASE": str(case)})
def external(name, path):
    if path is not None:
        environment[name] = str(path.resolve())

external("XAGA_GKI_ROM_IMAGES", args.rom_images)
external("XAGA_GKI_BASE_IMAGES", args.base_images or workspace / "artifacts/xaga-feature-repair/final-6a8485f6c-20261129T052446Z")
external("XAGA_GKI_BASE_DISK", args.base_disk or case / "google-gki-old-vendor-repro/lu2.img")
external("XAGA_GKI_DTBO", args.dtbo or workspace / "artifacts/xaga-full-6a8485f6c-20261129T025825Z/dtbo.img")

lock = json.loads((SCRIPTS / "inputs.lock.json").read_text())
for name, expected in lock["workspace_files"].items():
    assert digest(workspace / name) == expected, name
for name, expected in lock["case_files"].items():
    assert digest(case / name) == expected, name
base_images = Path(environment["XAGA_GKI_BASE_IMAGES"])
for name, expected in lock["baseline_files"].items():
    assert digest(base_images / name) == expected, name
assert digest(Path(environment["XAGA_GKI_DTBO"])) == lock["dtbo_sha256"]
if args.rom_images is not None:
    for name, expected in lock["rom_files"].items():
        assert digest(args.rom_images.resolve() / name) == expected, name

record = {"official_Image_sha256": IMAGE_SHA256, "exact_common_revision": GKI_REVISION,
          "workspace": str(workspace), "case": str(case), "stage": args.stage,
          "compiler_version": subprocess.check_output([compiler, "--version"], text=True),
          "config_sha256": digest(case / "official-gki.config"),
          "compiler_packaging_is_not_the_original_build_packaging": True,
          "input_lock_sha256": digest(SCRIPTS / "inputs.lock.json"),
          "all_locked_external_inputs_verified": True, "completed": False, "steps": []}

def run(script, *options, collection=False):
    command = [sys.executable, str(SCRIPTS / script), *map(str, options)]
    log = case / ("workflow-" + script.removesuffix(".py") + ".log")
    print("RUN", " ".join(command), flush=True)
    with log.open("w") as stream:
        result = subprocess.run(command, env=environment, stdout=stream, stderr=subprocess.STDOUT)
    record["steps"].append({"command": command, "log": str(log), "exit_code": result.returncode,
                            "object_collection_only": collection})
    (case / "workflow-run.json").write_text(json.dumps(record, indent=2) + "\n")
    if result.returncode and not collection:
        raise SystemExit(f"{script} failed ({result.returncode}); inspect {log}")
    if result.returncode:
        print("Broad object collection did not link; final Recovery selection must still pass strict modpost.", flush=True)

for stage in STAGES if args.stage == "all" else [args.stage]:
    if stage == "audit":
        run("audit-official-exports.py")
    elif stage == "prepare":
        run("prepare-gki-external-build.py")
    elif stage == "helpers":
        run("build-exact-gki-helpers.py")
    elif stage == "collect":
        run("build-vendor-exact-gki.py", "--jobs", args.jobs, "--log-name", "vendor-object-collection", collection=True)
    elif stage == "select":
        run("scan-gki-object-dependencies.py")
        selection = json.loads((case / "gki-object-dependency-audit.json").read_text())
        expected_omissions = {"8250_mtk", "cqhci", "drm_display_helper", "isee",
                              "mt6359p_battery", "mtk-uart-apdma", "mtk_wdt", "rpmb-core"}
        assert set(selection["missing_seed_modules"]) == expected_omissions, selection["missing_seed_modules"]
        assert len(selection["selected"]) == 157
        assert not selection["unresolved_strong_imports"]
        assert not selection["ambiguous_provider_symbols"]
        assert not selection["GKI_core_or_protected_export_ownership_violations"]
    elif stage == "link":
        run("build-vendor-exact-gki.py", "--recovery-selection", "--jobs", args.jobs, "--log-name", "vendor-recovery-strict")
    elif stage == "images":
        assert "XAGA_GKI_ROM_IMAGES" in environment, "--rom-images is required"
        flags = ["--output", args.images, "--recovery-userspace", args.recovery_userspace]
        if args.recovery_userspace == "skyward":
            flags.append("--emulator-no-haptics")
        run("prepare-recovery-gki-images.py", *flags)
    elif stage == "disk":
        run("prepare-recovery-gki-avb-test.py", "--images", args.images, "--output", args.disk_output)
    elif stage == "check":
        print(json.dumps(record, indent=2))

assert digest(image) == IMAGE_SHA256
assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=common)
record["completed"] = True
(case / "workflow-run.json").write_text(json.dumps(record, indent=2) + "\n")
(case / ("workflow-stage-" + args.stage + ".json")).write_text(json.dumps(record, indent=2) + "\n")
