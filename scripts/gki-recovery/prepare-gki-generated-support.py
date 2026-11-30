#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Generate policy/link/BTF build inputs without altering the official core."""
import argparse
import hashlib
import json
from pathlib import Path
import os
import shutil
import subprocess

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
SOURCE = WS / "gki-common-6.12"
OUT = CASE / "gki-external-out"
COMPILER = WS / "gki-clang-prebuilts/clang-r536225/bin"
parser = argparse.ArgumentParser()
parser.add_argument("--check", action="store_true", help="Compare existing generated inputs; never overwrite them")
args = parser.parse_args()
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip() == "501f58f107abffc12890886764a1be3641742660"
assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=SOURCE)
assert (OUT / ".config").read_bytes() == (CASE / "official-gki.config").read_bytes()
records = {}

def prepared(relative, data, words=False):
    path = OUT / relative
    if path.exists():
        observed = path.read_bytes()
        assert (observed.split() == data.split()) if words else observed == data, relative
    else:
        assert not args.check, relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    records[relative] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "regenerated_from_official_inputs": True}

namespace = {}
exec(compile((SOURCE / "modules.bzl").read_text(), str(SOURCE / "modules.bzl"), "exec"), namespace)
protected = namespace["get_gki_protected_modules_list"]("arm64")
prepared("protected_module_names_list", "".join(name.removesuffix(".ko") + "\n" for name in protected).encode())
permitted = json.loads((CASE / "official-permitted-imports.json").read_text())
assert permitted["Image_sha256"] == hashlib.sha256((WS / "gki-prebuilts-6.12/kernel-6.12").read_bytes()).hexdigest()
prepared("abi_symbollist.raw", "".join(name + "\n" for name in sorted(permitted["symbols"])).encode())
command = [str(COMPILER / "clang-19"), "-E", "-P", "-x", "assembler-with-cpp", "-D__ASSEMBLY__", "-D__KERNEL__", "-include", str(SOURCE / "include/linux/kconfig.h")]
for path in [SOURCE / "arch/arm64/include", OUT / "arch/arm64/include/generated", SOURCE / "include", OUT / "include"]:
    command += ["-I", str(path)]
command += [str(SOURCE / "scripts/module.lds.S")]
prepared("scripts/module.lds", subprocess.check_output(command), words=True)

# These two const-correctness changes affect the native host utility only.
# Build it from the exact common source; no guest image or core object is built.
host = CASE / "btf-host-source"
resolver = OUT / "tools/bpf/resolve_btfids/resolve_btfids"
if not args.check and not resolver.exists():
    if not host.exists():
        host.mkdir()
        for name in ["tools/bpf/resolve_btfids", "tools/lib", "tools/include", "tools/arch", "tools/build", "tools/scripts", "include"]:
            shutil.copytree(SOURCE / name, host / name, dirs_exist_ok=True)
        (host / "scripts").mkdir()
        shutil.copy2(SOURCE / "scripts/bpf_doc.py", host / "scripts/bpf_doc.py")
        path = host / "tools/lib/bpf/libbpf.c"
        content = path.read_text()
        for old, new in [("\tchar *res;", "\tconst char *res;"), ("\t\t\tchar *next_path;", "\t\t\tconst char *next_path;")]:
            assert content.count(old) == 1, old
            content = content.replace(old, new)
        path.write_text(content)
    target = resolver.parent
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(["make", "-C", str(host / "tools/bpf/resolve_btfids"), "OUTPUT=" + str(target) + "/", "HOSTCC=/usr/bin/clang", "HOSTCFLAGS=-std=gnu11", "-j8"], check=True)
assert resolver.is_file()
records["native_resolve_btfids"] = {"sha256": hashlib.sha256(resolver.read_bytes()).hexdigest(), "native_host_only": True}
report = {"check_only": args.check, "source_unchanged": True, "core_configuration_unchanged": True, "protected_module_count": len(protected), "permitted_import_count": len(permitted["symbols"]), "generated_inputs": records}
if not args.check:
    (CASE / "gki-generated-support.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))
