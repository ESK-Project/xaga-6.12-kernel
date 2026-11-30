#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Audit actual compiled object imports/exports before strict modpost; never fabricates providers."""
from collections import defaultdict
from pathlib import Path
import os
import hashlib
import json
import struct
CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
VENDOR = CASE / "gki-module-source/vendor/device_modules"
HELPERS = CASE / "gki-helper-source"

def symbols(path):
    data = path.read_bytes()
    assert data[:6] == b"\x7fELF\x02\x01"
    assert struct.unpack_from("<HH", data, 16) == (1, 183)
    table = struct.unpack_from("<Q", data, 40)[0]
    entrysize, count, names = struct.unpack_from("<HHH", data, 58)
    assert entrysize == 64
    sections = [struct.unpack_from("<IIQQQQIIQQ", data, table + i * 64) for i in range(count)]
    undefined, weak, exports = set(), set(), set()
    for section in sections:
        if section[1] != 2:
            continue
        strings = sections[section[6]]
        strings = data[strings[4]:strings[4] + strings[5]]
        for pos in range(section[4], section[4] + section[5], section[9]):
            name, binding, _, index, _, _ = struct.unpack_from("<IBBHQQ", data, pos)
            name = strings[name:strings.index(b"\0", name)].decode()
            if index == 0 and binding >> 4 in [1, 2]:
                (undefined if binding >> 4 == 1 else weak).add(name)
            if name.startswith("__ksymtab_"):
                exports.add(name.removeprefix("__ksymtab_"))
            if name.startswith("__export_symbol_"):
                exports.add(name.removeprefix("__export_symbol_"))
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "strong_imports": sorted(undefined - {"__this_module"}), "weak_imports": sorted(weak), "exports": sorted(exports)}

modules = {}
for path in [Path(line) for line in (VENDOR / "modules.order").read_text().splitlines()] + sorted(HELPERS.rglob("*.ko")):
    assert path.stem not in modules, path
    modules[path.stem] = symbols(path)
for name in ["mii", "usbnet", "usbserial"]:
    modules[name] = symbols(WS / "gki-prebuilts-6.12" / (name + ".ko"))
    modules[name]["official_signed_GKI_module"] = True
kernel = set(json.loads((CASE / "official-kernel-exports.json").read_text())["exports"])
protected = set(json.loads((CASE / "official-protected-exports.json").read_text())["symbols"])
providers = defaultdict(list)
for name, record in modules.items():
    for symbol in record["exports"]:
        providers[symbol].append(name)
seeds = json.loads((CASE / "old-recovery-module-load.json").read_text())
missing_seeds = sorted(set(seeds) - modules.keys())
selected = set(seeds) & modules.keys()
unknown = {}
ambiguous = {}
while True:
    size = len(selected)
    for name in sorted(selected):
        for symbol in modules[name]["strong_imports"]:
            if symbol in kernel:
                continue
            choices = providers.get(symbol, [])
            if len(choices) == 1:
                selected.add(choices[0])
            elif choices:
                active = [choice for choice in choices if choice in selected]
                if len(active) != 1:
                    ambiguous[symbol] = choices
            else:
                unknown.setdefault(name, []).append(symbol)
    if len(selected) == size:
        break
for name in unknown:
    unknown[name] = sorted(set(unknown[name]))
conflicts = {name: {"duplicates_GKI_core": sorted(set(record["exports"]) & kernel), "exports_protected_GKI_symbols_unsigned": sorted(set(record["exports"]) & protected)} for name, record in modules.items() if not record.get("official_signed_GKI_module") and (set(record["exports"]) & (kernel | protected))}
record = {"compiled_module_objects": len(modules), "old_recovery_seed_count": len(seeds), "missing_seed_modules": missing_seeds, "recovery_closure_count": len(selected), "selected": sorted(selected), "unresolved_strong_imports": unknown, "ambiguous_provider_symbols": ambiguous, "GKI_core_or_protected_export_ownership_violations": conflicts, "actual_objects": modules}
(CASE / "recovery-vendor.modules.order").write_text("".join(modules[name]["path"] + "\n" for name in sorted(selected) if modules[name]["path"].endswith(".o")))
(CASE / "gki-object-dependency-audit.json").write_text(json.dumps(record, indent=2) + "\n")
print(json.dumps({key: value for key, value in record.items() if key not in ["actual_objects", "selected"]}, indent=2), flush=True)
