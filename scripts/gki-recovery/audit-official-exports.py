#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Extract actual GKI exports/CRCs from the unmodified Image and its System.map."""
import collections
import hashlib
import json
from pathlib import Path
import os
import re
import struct

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WS = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
GKI = WS / 'gki-prebuilts-6.12'
image = (GKI / 'kernel-6.12').read_bytes()
symbols = {}
for line in (GKI / 'System.map').read_text().splitlines():
    address, kind, name = line.split()
    symbols[name] = int(address, 16)
base = symbols['_text']

def offset(address, size=1):
    result = address - base
    assert 0 <= result and result + size <= len(image), (hex(address), size)
    return result

def cstring(address):
    start = offset(address)
    end = image.index(bytes(1), start)
    return image[start:end].decode()

exports = {}
for suffix, license in [('', 'EXPORT_SYMBOL'), ('_gpl', 'EXPORT_SYMBOL_GPL')]:
    start, end = (symbols[x + suffix] for x in ['__start___ksymtab', '__stop___ksymtab'])
    crc_start, crc_end = (symbols[x + suffix] for x in ['__start___kcrctab', '__stop___kcrctab'])
    assert (end - start) % 12 == 0
    count = (end - start) // 12
    assert crc_end - crc_start == count * 4
    for index in range(count):
        address = start + index * 12
        value, name, namespace = struct.unpack_from('<iii', image, offset(address, 12))
        name = cstring(address + 4 + name)
        namespace = cstring(address + 8 + namespace)
        crc = struct.unpack_from('<I', image, offset(crc_start + index * 4, 4))[0]
        assert name not in exports
        exports[name] = {'crc': crc, 'export_type': license, 'namespace': namespace}

stg = {}
for block in re.findall(r'elf_symbol \{\n(.*?)\n\}', (GKI / 'abi.stg').read_text(), re.S):
    name = re.search(r'^  name: "([^"]+)"$', block, re.M)
    crc = re.search(r'^  crc: (0x[0-9a-f]+)$', block, re.M)
    if name and crc:
        stg[name[1]] = int(crc[1], 16)
cross_checked = 0
for name, record in exports.items():
    if name in stg:
        assert record['crc'] == stg[name], (name, record, stg[name])
        cross_checked += 1
assert cross_checked > 5000
output = CASE / 'official-kernel.Module.symvers'
symvers = ''.join(f"0x{r['crc']:08x}\t{n}\tvmlinux\t{r['export_type']}\t{r['namespace']}\n" for n, r in sorted(exports.items()))
if output.exists():
    assert output.read_text() == symvers
else:
    output.write_text(symvers)
(CASE / 'official-kernel-exports.json').write_text(json.dumps({'Image_sha256': hashlib.sha256(image).hexdigest(), 'System.map_sha256': hashlib.sha256((GKI / 'System.map').read_bytes()).hexdigest(), 'source': 'actual Image __ksymtab/__kcrctab; not the vendor build symvers', 'abi_stg_crc_cross_checks': cross_checked, 'exports': exports}, indent=2) + '\n')

# These are the runtime Image policy tables, not external-modpost generated stubs.
for table, count_expected, filename in [
    ('protected_symbol_exports', 590, 'official-protected-exports.json'),
    ('permitted_symbol_imports', 9265, 'official-permitted-imports.json'),
]:
    count = struct.unpack_from('<Q', image, offset(symbols[table + '_count'], 8))[0]
    assert count == count_expected, (table, count)
    pointers = struct.unpack_from('<' + str(count) + 'Q', image, offset(symbols[table], count * 8))
    names = [cstring(pointer) for pointer in pointers]
    assert names == sorted(set(names)), table
    (CASE / filename).write_text(json.dumps({
        'source': 'actual unmodified Image ' + table + ' array/count',
        'Image_sha256': hashlib.sha256(image).hexdigest(),
        'count': count, 'symbols': names,
    }, indent=2) + chr(10))

old = json.loads((Path(os.environ['XAGA_GKI_BASE_IMAGES']) / 'module-audit.json').read_text())
providers = {name for module in old['modules'].values() for name in module['exports']}
rows = {}
missing_counts = collections.Counter()
for name, module in old['modules'].items():
    imports = module['imports']
    mismatch = {n: {'module': crc, 'official': exports[n]['crc']} for n, crc in imports.items() if n in exports and crc != exports[n]['crc']}
    missing = sorted(set(imports) - exports.keys() - providers)
    missing_counts.update(missing)
    rows[name] = {'stage': module.get('stage'), 'vermagic': module['vermagic'], 'official_crc_mismatches': mismatch, 'missing_from_actual_GKI_and_vendor_providers': missing}
summary = {'official_kernel_exports': len(exports), 'abi_stg_cross_checked': cross_checked, 'module_layout_crc': exports['module_layout']['crc'], 'modules_audited_from_frozen_publication': len(rows), 'modules_with_crc_mismatch': sum(bool(r['official_crc_mismatches']) for r in rows.values()), 'modules_with_missing_provider': sum(bool(r['missing_from_actual_GKI_and_vendor_providers']) for r in rows.values()), 'missing_symbols_by_module_count': missing_counts.most_common(), 'module_details': rows, 'runtime_compatibility_pass': False, 'vermagic_structure_CFI_KMI_policy_require_additional_gates': True}
(CASE / 'old-vendor-official-abi-differences.json').write_text(json.dumps(summary, indent=2) + '\n')
print(json.dumps({k: v for k, v in summary.items() if k != 'module_details'}, indent=2))
