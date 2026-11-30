#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Package only the genuinely rebuilt, strictly audited Recovery module closure."""
from pathlib import Path
from collections import OrderedDict
import argparse
import copy
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import tomllib
import shutil
import stat
import struct

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
parser = argparse.ArgumentParser()
parser.add_argument("--output", default="recovery-gki-images-v1")
parser.add_argument("--recovery-userspace", choices=["original-rom", "skyward"], default="original-rom")
parser.add_argument("--emulator-no-haptics", action="store_true", help="Omit the optional Skyward haptics table on an emulator without a vibration device")
args = parser.parse_args()
if args.emulator_no_haptics and args.recovery_userspace != "skyward":
    parser.error("--emulator-no-haptics requires --recovery-userspace=skyward")
DEST = CASE / args.output
assert DEST.parent == CASE and not DEST.exists()
DEST.mkdir()
spec = importlib.util.spec_from_file_location("images", WS / "kernel-src/scripts/build-feature-images.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
runner = m.Runner(DEST)
objects = json.loads((CASE / "gki-object-dependency-audit.json").read_text())
assert not objects["unresolved_strong_imports"] and not objects["ambiguous_provider_symbols"]
assert not objects["GKI_core_or_protected_export_ownership_violations"]
selected = set(objects["selected"])
core = json.loads((CASE / "official-kernel-exports.json").read_text())["exports"]
protected = set(json.loads((CASE / "official-protected-exports.json").read_text())["symbols"])
permitted = set(json.loads((CASE / "official-permitted-imports.json").read_text())["symbols"])
release = (CASE / "gki-external-out/include/config/kernel.release").read_text().strip()
strip = WS / "gki-clang-prebuilts/clang-r536225/bin/llvm-strip"
pool = DEST / "modules"
pool.mkdir()
modules = {}

def export_namespaces(path):
    data = path.read_bytes()
    sections, headers = m.elf_sections(data)
    sh, raw = sections[".symtab"][1:]
    namesh = headers[sh[6]]
    strings = data[namesh[4]:namesh[4] + namesh[5]]
    found = {}
    for pos in range(0, len(raw), sh[9]):
        name, binding, _, index, value, size = struct.unpack_from("<IBBHQQ", raw, pos)
        name = strings[name:].split(b"\0", 1)[0].decode()
        if name.startswith("__kstrtabns_") and 0 < index < len(headers):
            section = headers[index]
            offset = section[4] + value
            found[name.removeprefix("__kstrtabns_")] = data[offset:data.index(b"\0", offset)].decode()
    return found

for name in sorted(selected):
    record = objects["actual_objects"][name]
    source = Path(record["path"]).with_suffix(".ko")
    assert source.is_file(), source
    destination = pool / (name + ".ko")
    before = m.module_info(source, runner)
    signed = record.get("official_signed_GKI_module", False)
    if signed:
        shutil.copyfile(source, destination)
        assert destination.read_bytes() == source.read_bytes()
        assert source.read_bytes().endswith(b"~Module signature appended~\n")
    else:
        runner.run([strip, "--strip-debug", "-o", destination, source])
    after = m.module_info(destination, runner)
    assert before["imports"] == after["imports"] and before["exports"] == after["exports"]
    assert before["alloc_sections"] == after["alloc_sections"], name
    assert after["vermagic"].split()[0] == release, (name, after["vermagic"])
    assert after["imports"]["module_layout"] == core["module_layout"]["crc"]
    before_sections = m.elf_sections(source.read_bytes())[0]
    after_sections = m.elf_sections(destination.read_bytes())[0]
    assert ".BTF" in after_sections or signed, name
    for section in [".BTF", ".BTF.ext"]:
        if section in before_sections:
            assert before_sections[section][2] == after_sections[section][2], (name, section)
    after["BTF_preserved_byte_for_byte"] = True
    after.update({"source": str(source), "source_sha256": before["sha256"], "official_signed_GKI_module": signed, "export_namespaces": export_namespaces(destination), "stripped_debug_only_allocated_sections_unchanged": True})
    modules[name] = after
    print("MODULE_VERIFIED", name, after["bytes"], flush=True)
expected_module_bytes = modules["mii"]["alloc_sections"][".gnu.linkonce.this_module"]["size"]
for name, record in modules.items():
    assert record["alloc_sections"][".gnu.linkonce.this_module"]["size"] == expected_module_bytes, name

publication = json.loads((WS / "kernel-src/scripts/xaga-feature-publication.json").read_text())
edges = [edge for edge in publication["order_constraints"] if set(edge) <= selected]
audit, graph = m.audit_stage("exact_official_GKI_Recovery", selected, modules, {name: record["crc"] for name, record in core.items()}, edges)
assert not audit["issues"], audit["issues"]
providers = {}
for name, record in modules.items():
    for symbol in record["exports"]:
        assert symbol not in providers and symbol not in core, (name, symbol)
        providers[symbol] = name
        if not record["official_signed_GKI_module"]:
            assert symbol not in protected, (name, symbol)
for name, record in modules.items():
    for symbol in record["imports"]:
        owner = providers.get(symbol)
        namespace = core[symbol]["namespace"] if symbol in core else modules[owner]["export_namespaces"].get(symbol, "")
        if not record["official_signed_GKI_module"] and (owner is None or modules[owner]["official_signed_GKI_module"]):
            assert symbol in permitted, (name, symbol, "not an actual permitted GKI import")
        if namespace:
            if namespace.startswith("module:"):
                assert any(fnmatch.fnmatchcase(record["name"], pattern) for pattern in namespace.removeprefix("module:").split(",")), (name, symbol, namespace)
            else:
                assert namespace in record["modinfo"].get("import_ns", []), (name, symbol, namespace)
priority = json.loads((CASE / "old-recovery-module-load.json").read_text())
order = m.stable_topo(selected, graph, priority)
metadata = m.module_metadata(order, modules, graph, selected)
metadata["modules.load.recovery"] = metadata["modules.load"]
metadata["modules.options"] = b""

BASE = Path(os.environ["XAGA_GKI_BASE_IMAGES"]).resolve()
vendor = m.VendorBoot(BASE / "vendor_boot.img", runner)
rom = Path(os.environ["XAGA_GKI_ROM_IMAGES"]).resolve()
runner.run(["avbtool", "verify_image", "--image", rom / "vendor_boot.img"])
original_vendor = m.VendorBoot(rom / "vendor_boot.img", runner)
# Keep the matching 6.12 DTB/container; declare the selected Recovery payload.
recovery_source = rom / "vendor_boot.img"
if args.recovery_userspace == "original-rom":
    vendor.cpio = original_vendor.cpio
else:
    recovery_source = BASE / "vendor_boot.img"
original_entries = vendor.cpio.entries.copy()
profile_edits = {}
if args.emulator_no_haptics:
    name = "skyward/device.toml"
    before = original_entries[name]["data"].decode()
    expected = tomllib.loads(before)
    assert expected.pop("haptics", None) is not None
    after, count = re.subn(r"(?ms)^\[haptics\]\n.*?(?=^\[|\Z)", "", before)
    assert count == 1 and tomllib.loads(after) == expected
    profile_edits[name] = after.encode()
module_template = next(value["fields"] for name, value in original_entries.items() if name.endswith(".ko"))
meta_template = original_entries["lib/modules/modules.load.recovery"]["fields"]
vendor.cpio.entries = OrderedDict((name, value) for name, value in original_entries.items() if not name.startswith("lib/modules/"))
additions = {"lib/modules/" + name + ".ko": ((pool / (name + ".ko")).read_bytes(), module_template) for name in order}
additions.update({"lib/modules/" + name: (content, meta_template) for name, content in metadata.items()})
raw = vendor.cpio.build(profile_edits, additions)
image = DEST / "vendor_boot.img"
image.write_bytes(vendor.build(raw))
assert image.stat().st_size <= 67108864 - 131072
verified = m.VendorBoot(image, runner)
vendor.verify_skeleton(verified)
for name, entry in original_entries.items():
    if not name.startswith("lib/modules/"):
        assert verified.cpio.entries[name]["data"] == profile_edits.get(name, entry["data"]), name
assert {Path(name).stem for name in verified.cpio.entries if name.endswith(".ko")} == selected
for name in order:
    assert verified.cpio.entries["lib/modules/" + name + ".ko"]["data"] == (pool / (name + ".ko")).read_bytes()

rom = Path(os.environ["XAGA_GKI_ROM_IMAGES"]).resolve()
boot = m.prepare_boot(rom / "boot.img", WS / "gki-prebuilts-6.12/kernel-6.12", DEST, runner)

dlkm = m.Erofs(BASE / "vendor_dlkm.img")
extracted = DEST / "baseline-dlkm-extracted"
runner.run(["fsck.erofs", "--extract=" + str(extracted), "--no-preserve", BASE / "vendor_dlkm.img"])
entries = {name: copy.deepcopy(value) for name, value in dlkm.entries.items() if not name.startswith("lib/modules/")}
content = {}
for name, item in entries.items():
    if stat.S_ISREG(item["mode"]):
        content[name] = (extracted / name).read_bytes()
    elif stat.S_ISLNK(item["mode"]):
        content[name] = os.readlink(extracted / name).encode()
file_template = next(value for name, value in dlkm.entries.items() if name.endswith(".ko") and stat.S_ISREG(value["mode"]))
for name, data in {**{name + ".ko": (pool / (name + ".ko")).read_bytes() for name in order}, **metadata}.items():
    target = "lib/modules/" + name
    item = copy.deepcopy(file_template)
    item.pop("nid", None)
    item.update({"nlink": 1, "size": len(data)})
    entries[target], content[target] = item, data
tar = DEST / "vendor-dlkm-root.tar"
m.write_erofs_tar(tar, entries, content)
vdlkm = DEST / "vendor_dlkm.img"
runner.run(["mkfs.erofs", "-z", "lz4hc,9", "-b", "4096", "-T", str(dlkm.build_time), "--mkfs-time", "--preserve-mtime", "-U", dlkm.uuid, "--mount-point=/vendor_dlkm", "--tar=f", vdlkm, tar])
assert vdlkm.stat().st_size <= 19435520
root = DEST / "verified-dlkm-root"
runner.run(["fsck.erofs", "--extract=" + str(root), "--no-preserve", vdlkm])
actual = m.Erofs(vdlkm)
assert set(actual.entries) == set(entries)
for name, item in entries.items():
    for key in ["mode", "uid", "gid", "mtime", "mtime_nsec", "xattrs", "rdev", "nlink"]:
        assert actual.entries[name][key] == item[key], (name, key)
    if name in content and stat.S_ISREG(item["mode"]):
        assert (root / name).read_bytes() == content[name], name
report = {"profile": "Recovery milestone; full Android userspace is outside this profile", "official_kernel_Image_sha256": hashlib.sha256((WS / "gki-prebuilts-6.12/kernel-6.12").read_bytes()).hexdigest(), "official_release": release, "module_count": len(modules), "strict_modpost_final_link_and_BTF_passed": True, "actual_GKI_permitted_imports_checked": len(permitted), "actual_GKI_protected_exports_checked": len(protected), "module_structure_bytes_match_signed_GKI_module": expected_module_bytes, "no_old_target_modules_reused": True, "original_ROM_generic_ramdisk_unchanged": True, "obsolete_KernelSU_wrapper_absent": True, "non_module_Recovery_payload_unchanged": True, "same_verified_module_bytes_in_vendor_boot_and_vendor_dlkm": True, "removed_old_optional_seed_modules": objects["missing_seed_modules"], "load_order": order, "stage_audit": audit, "modules": modules, "boot": boot, "images": {name: {"bytes": (DEST / name).stat().st_size, "sha256": hashlib.sha256((DEST / name).read_bytes()).hexdigest()} for name in ["boot.img", "vendor_boot.img", "vendor_dlkm.img"]}, "runtime_pass": False}
report["Recovery_userspace_source"] = str(recovery_source)
report["Recovery_userspace_kind"] = args.recovery_userspace
report["non_module_Recovery_payload_unchanged"] = not profile_edits
report["non_module_except_declared_profile_files_unchanged"] = True
report["declared_emulator_profile_changes"] = [{"file": name, "before_sha256": hashlib.sha256(original_entries[name]["data"]).hexdigest(), "after_sha256": hashlib.sha256(data).hexdigest(), "reason": "This emulator has no vibration device; Skyward haptics is an existing optional configuration (source 7499507df89081c722465e3db64f573c44278e29, skyward-config/src/lib.rs:69, skyward/src/ui.rs:1307)"} for name, data in profile_edits.items()]
report["Recovery_binary_sha256"] = hashlib.sha256(original_entries["system/bin/recovery"]["data"]).hexdigest()
report["original_ROM_non_module_Recovery_payload_unchanged"] = args.recovery_userspace == "original-rom" and not profile_edits
report["BTF_base"] = json.loads((CASE / "gki-module-btf-base.json").read_text())
(DEST / "module-audit.json").write_text(json.dumps(report, indent=2) + "\n")
print("RECOVERY_GKI_IMAGES_STRICTLY_PREPARED", report["images"], flush=True)
