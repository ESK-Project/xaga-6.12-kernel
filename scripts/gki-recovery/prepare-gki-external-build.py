#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Prepare external C modules from real GKI headers/config, keeping GKI core read-only."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
SOURCE = WS / "gki-common-6.12"
OLD = WS / "kernel-src"
OUT = CASE / "gki-external-out"
OUT.mkdir(exist_ok=False)
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip() == "501f58f107abffc12890886764a1be3641742660"
assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=SOURCE)

headers = CASE / "official-generated-headers"
headers.mkdir(exist_ok=False)
with tarfile.open(CASE / "official-kheaders.tar.xz", "r:xz") as archive:
    for item in archive:
        name = Path(item.name.removeprefix("./"))
        assert not name.is_absolute() and ".." not in name.parts
        if not item.isfile():
            assert item.isdir(), (item.name, item.type)
            continue
        target = headers / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.extractfile(item) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
for name in ["include/generated", "arch/arm64/include/generated"]:
    assert (headers / name).is_dir()
    shutil.copytree(headers / name, OUT / name)
config = (CASE / "official-gki.config").read_text()
shutil.copyfile(CASE / "official-gki.config", OUT / ".config")
values = dict(line.split("=", 1) for line in config.splitlines() if line.startswith("CONFIG_") and "=" in line)
parsed = {}
for line in (OUT / "include/generated/autoconf.h").read_text().splitlines():
    match = re.fullmatch(r"#define (CONFIG_\w+) (.+)", line)
    if match:
        parsed[match[1]] = match[2]
expected = {}
for key, value in values.items():
    expected[key + "_MODULE" if value == "m" else key] = "1" if value in ["y", "m"] else value
assert parsed == expected, {"config_only": sorted(expected.keys() - parsed.keys()), "header_only": sorted(parsed.keys() - expected.keys()), "different": [key for key in expected.keys() & parsed.keys() if expected[key] != parsed[key]]}
(OUT / "include/config").mkdir(parents=True)
(OUT / "include/config/auto.conf").write_text("# Exact official IKCONFIG; no vendor or core overrides.\n" + "".join(key + "=" + (json.loads(value) if value.startswith(chr(34)) else value) + "\n" for key, value in values.items()))
(OUT / "include/config/auto.conf.cmd").write_text("# Prepared from the matching official kheaders/IKCONFIG for external modules only.\n")
rustcfg = []
for key, value in values.items():
    if value in ["y", "m"]:
        rustcfg.append("--cfg=" + key)
    value = json.loads(value) if value.startswith(chr(34)) else value
    rustcfg.append("--cfg=" + key + "=" + json.dumps(value))
(OUT / "include/generated/rustc_cfg").write_text("\n".join(rustcfg) + "\n")
release = re.search(r"#define UTS_RELEASE \"([^\"]+)\"", (OUT / "include/generated/utsrelease.h").read_text())[1]
(OUT / "include/config/kernel.release").write_text(release + "\n")
shutil.copyfile(CASE / "official-kernel.Module.symvers", OUT / "Module.symvers")
for name in ["vmlinux", "System.map"]:
    (OUT / name).symlink_to(WS / "gki-prebuilts-6.12" / name)

# Host-native helpers have identical source; no old target modules/objects are reused.
checks = ["scripts/basic/fixdep.c"]
checks += ["scripts/mod/" + p.name for p in (SOURCE / "scripts/mod").iterdir() if p.suffix in [".c", ".h"]]
checks += ["scripts/gendwarfksyms/" + p.name for p in (SOURCE / "scripts/gendwarfksyms").iterdir() if p.suffix in [".c", ".h"]]
for name in checks:
    assert (SOURCE / name).read_bytes() == (OLD / "kernel" / name).read_bytes(), name
helpers = []
for name in ["scripts/basic/fixdep", "scripts/mod/modpost", "scripts/gendwarfksyms/gendwarfksyms"]:
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(OLD / "out" / name, path)
    helpers.append({"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "host_native_only": True})

# Export the actual reviewed vendor working tree, including uncommitted GKI ports.
# Never copy target objects, generated build output, or the old core source.
module_source = CASE / "gki-module-source"
module_source.mkdir(exist_ok=False)
source_revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=OLD, text=True).strip()
files = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "vendor/device_modules"], cwd=OLD).decode().split(chr(0))
source_hashes = {}
for name in sorted(set(files) - {""}):
    relative = Path(name)
    assert not relative.is_absolute() and ".." not in relative.parts
    assert relative.suffix not in [".o", ".ko", ".cmd"], name
    source = OLD / relative
    if not source.exists() and not source.is_symlink():
        continue  # A tracked deletion is part of the recorded working-tree patch.
    target = module_source / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target, follow_symlinks=False)
    source_hashes[name] = hashlib.sha256(os.readlink(source).encode() if source.is_symlink() else source.read_bytes()).hexdigest()
(CASE / "vendor-source-files.json").write_text(json.dumps(source_hashes, indent=2) + "\n")
(CASE / "vendor-working-tree.patch").write_bytes(subprocess.check_output(["git", "diff", "HEAD", "--binary", "--", "vendor/device_modules"], cwd=OLD))
subprocess.run([sys.executable, str(Path(__file__).with_name("prepare-gki-generated-support.py"))], check=True)
subprocess.run([sys.executable, str(Path(__file__).with_name("prepare-gki-btf-base.py"))], check=True)
record = {"external_C_modules_only": True, "GKI_source_revision": "501f58f107abffc12890886764a1be3641742660", "vendor_source_revision": source_revision, "kernel_release_from_official_generated_header": release, "official_config_sha256": hashlib.sha256((OUT / ".config").read_bytes()).hexdigest(), "official_generated_autoconf_matches_IKCONFIG_exactly": True, "host_helpers_with_verified_identical_sources": helpers, "compared_host_helper_source_files": checks, "output": str(OUT), "module_source": str(module_source)}
(CASE / "gki-external-build-inputs.json").write_text(json.dumps(record, indent=2) + "\n")
print(json.dumps(record, indent=2), flush=True)
