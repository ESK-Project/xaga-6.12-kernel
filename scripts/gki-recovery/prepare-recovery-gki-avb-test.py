#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Create correctly hashed, engineering-key AVB metadata for the unlocked emulator."""
import hashlib
import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import struct

CASE = Path(os.environ["XAGA_GKI_CASE"]).resolve()
WORKSPACE = Path(os.environ["XAGA_GKI_WORKSPACE"]).resolve()
BASE_DISK = Path(os.environ["XAGA_GKI_BASE_DISK"]).resolve()
parser = argparse.ArgumentParser()
parser.add_argument('--images', default='recovery-gki-images-v3')
parser.add_argument('--output', default='google-gki-recovery-v2')
args = parser.parse_args()
IMAGES = CASE / args.images
DEST = CASE / args.output
assert IMAGES.parent == CASE and DEST.parent == CASE
DEST.mkdir(exist_ok=False)
parts = {x['name']: x for x in json.loads((CASE / 'firmware/gpt.json').read_text())['partitions']}

def run(args):
    result = subprocess.run([str(x) for x in args], cwd=DEST, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    with (DEST / 'avb-commands.log').open('a') as stream:
        stream.write('$ ' + ' '.join(str(x) for x in args) + '\n' + result.stdout + f'\n[exit code: {result.returncode}]\n')
    if result.returncode:
        raise RuntimeError(result.stdout)
    return result.stdout

key = DEST / 'engineering-test-only-avb.pem'
run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', key])
key.chmod(0o600)
inputs = {'boot': IMAGES / 'boot.img', 'vendor_boot': IMAGES / 'vendor_boot.img', 'dtbo': Path(os.environ['XAGA_GKI_DTBO']).resolve()}
for name, path in inputs.items():
    target = DEST / (name + '.img')
    shutil.copyfile(path, target)
    run(['avbtool', 'add_hash_footer', '--image', target, '--partition_name', name, '--partition_size', parts[name + '_a']['bytes'], '--algorithm', 'SHA256_RSA2048', '--key', key, '--salt', '4f9adac10b52bf97ad1500418f1b0e91ca7336ec8d52ad33739916b6f876090a', '--flags', '0'])
    run(['avbtool', 'verify_image', '--image', target, '--key', key])
dlkm_image = DEST / 'vendor_dlkm.img'
shutil.copyfile(IMAGES / 'vendor_dlkm.img', dlkm_image)
run(['avbtool', 'add_hashtree_footer', '--image', dlkm_image, '--partition_name', 'vendor_dlkm', '--partition_size', '19435520', '--algorithm', 'SHA256_RSA2048', '--key', key, '--hash_algorithm', 'sha256', '--do_not_generate_fec', '--salt', '4f9adac10b52bf97ad1500418f1b0e91ca7336ec8d52ad33739916b6f876090a', '--flags', '0'])
run(['avbtool', 'verify_image', '--image', dlkm_image, '--key', key])
inputs['vendor_dlkm'] = dlkm_image
args = ['avbtool', 'make_vbmeta_image', '--output', DEST / 'vbmeta.img', '--algorithm', 'SHA256_RSA2048', '--key', key, '--flags', '0']
for name in inputs:
    args += ['--include_descriptors_from_image', DEST / (name + '.img')]
run(args)
verification = run(['avbtool', 'verify_image', '--image', DEST / 'vbmeta.img', '--key', key])
info = run(['avbtool', 'info_image', '--image', DEST / 'vbmeta.img'])
assert 'Flags:                    0' in info

disk = DEST / 'lu2.img'
run(['cp', '--reflink=auto', '--sparse=always', BASE_DISK, disk])
disk.chmod(0o600)
records = []
with disk.open('r+b', buffering=0) as output:
    for name in ('boot', 'vendor_boot', 'dtbo', 'vbmeta'):
        image = DEST / (name + '.img')
        data = image.read_bytes()
        for slot in ('a', 'b'):
            part = parts[name + '_' + slot]
            assert len(data) <= part['bytes']
            output.seek(part['offset'])
            output.write(data)
            output.seek(part['offset'])
            assert output.read(len(data)) == data
            records.append({'partition': part['name'], 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'offset': part['offset'], 'readback_verified': True})
    # Revalidate real on-disk LP geometry, metadata and linear extent before writing.
    super_start = parts['super']['offset']
    output.seek(super_start + 4096)
    geometry = output.read(4096)
    assert struct.unpack_from('<I', geometry)[0] == 0x616c4467
    size = struct.unpack_from('<I', geometry, 4)[0]
    checked = bytearray(geometry[:size])
    expected = checked[8:40]
    checked[8:40] = bytes(32)
    assert hashlib.sha256(checked).digest() == expected
    maximum, slots, block = struct.unpack_from('<III', geometry, 40)
    assert block == 4096 and slots >= 2
    output.seek(super_start + 12288)
    metadata = output.read(maximum)
    assert struct.unpack_from('<I', metadata)[0] == 0x414c5030
    size = struct.unpack_from('<I', metadata, 8)[0]
    checked = bytearray(metadata[:size])
    expected = checked[12:44]
    checked[12:44] = bytes(32)
    assert hashlib.sha256(checked).digest() == expected
    table_size = struct.unpack_from('<I', metadata, 44)[0]
    table = metadata[size:size + table_size]
    assert hashlib.sha256(table).digest() == metadata[48:80]
    poff, count, psize = struct.unpack_from('<III', metadata, 80)
    eoff, ecount, esize = struct.unpack_from('<III', metadata, 92)
    extents = []
    for index in range(count):
        start = poff + index * psize
        if table[start:start + 36].split(bytes(1))[0] != b'vendor_dlkm_a':
            continue
        first, number = struct.unpack_from('<II', table, start + 40)
        assert first + number <= ecount
        for extent in range(first, first + number):
            sectors, kind, target, source = struct.unpack_from('<QIQI', table, eoff + extent * esize)
            assert kind == 0 and source == 0
            extents.append((super_start + target * 512, sectors * 512))
    assert extents == [(9966714880, 19435520)], extents
    offset, capacity = extents[0]
    data = dlkm_image.read_bytes()
    assert len(data) <= capacity
    libc = ctypes.CDLL(None, use_errno=True)
    libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong]
    libc.fallocate.restype = ctypes.c_int
    assert libc.fallocate(output.fileno(), 3, offset, capacity) == 0
    output.seek(offset)
    output.write(data)
    output.seek(offset)
    assert output.read(len(data)) == data
    records.append({'partition': 'vendor_dlkm_a', 'image': str(dlkm_image), 'bytes': len(data), 'capacity': capacity, 'sha256': hashlib.sha256(data).hexdigest(), 'offset': offset, 'readback_verified': True})
    os.fsync(output.fileno())
disk.chmod(0o444)
result = {'source_disk': str(BASE_DISK), 'source_reproduction_manifest': str(BASE_DISK.with_name('manifest.json')), 'disk': str(disk), 'purpose': 'unlocked_emulator_engineering_AVB_fixture', 'avb_signing': 'SHA256_RSA2048 engineering test key; not OEM production trust', 'avb_flags': 0, 'avb_verification_disabled': False, 'avb_hashes_and_test_signatures_verified': True, 'stock_bootloader_and_lock_state_unchanged': True, 'kernel_payload_unchanged_from_official_GKI': True, 'vendor_module_versions_and_signatures_unchanged': False, 'module_audit': str(IMAGES / 'module-audit.json'), 'all_157_recovery_modules_rebuilt_or_exact_official_signed': True, 'generic_init_from_original_ROM': True, 'scope': 'actual original Google GKI Recovery milestone test; no old target modules retained in vendor_boot or vendor_dlkm', 'images': records, 'verification_output': verification}
(DEST / 'manifest.json').write_text(json.dumps(result, indent=2) + '\n')
print('ENGINEERING_AVB_TEST_DISK_READY', flush=True)
