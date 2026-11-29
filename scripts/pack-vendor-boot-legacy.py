#!/usr/bin/env python3
"""Repack a Xaga vendor_boot v4 template with a 6.12 DTB and modules."""

import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

from mkdtimg import DT_TABLE_MAGIC, FDT_MAGIC, entry_payload, read_table


def run(*args, **kwargs):
    return subprocess.run(args, stdout=subprocess.PIPE, check=True, **kwargs).stdout


def replace_dtb(stock, dtb):
    if struct.unpack_from('>I', stock)[0] != DT_TABLE_MAGIC:
        if struct.unpack_from('>2I', stock) != (FDT_MAGIC, len(stock)):
            raise ValueError('Expected one raw FDT or one-entry DT table in the template')
        return dtb

    header, entries = read_table(stock)
    _, total, _, _, count, entries_offset, _, version = header
    if count != 1 or (version == 1 and entries[0][4] & 0xf):
        raise ValueError('Expected one uncompressed DT table entry in the template')
    entry_payload(stock, version, entries[0])
    size, start, *_ = entries[0]
    result = bytearray(stock[:start] + dtb + stock[start + size:])
    struct.pack_into('>I', result, 4, total + len(dtb) - size)
    struct.pack_into('>I', result, entries_offset, len(dtb))
    return result


def newc_entries(data):
    pos = 0
    while data[pos:pos + 6] == b'070701':
        length = int(data[pos + 54:pos + 62], 16)
        name_end = pos + 110 + int(data[pos + 94:pos + 102], 16)
        end = (((name_end + 3) & ~3) + length + 3) & ~3
        if end > len(data) or data[name_end - 1:name_end] != b'\0':
            raise ValueError('Truncated vendor ramdisk CPIO entry')
        name = data[pos + 110:name_end - 1]
        if name == b'TRAILER!!!':
            if any(memoryview(data)[end:]):
                raise ValueError('Unexpected data after the vendor ramdisk CPIO trailer')
            yield name, memoryview(data)[pos:end]
            return
        yield name.removeprefix(b'./').lstrip(b'/'), memoryview(data)[pos:end]
        pos = end
    raise ValueError('Vendor ramdisk must contain a complete newc archive')


def update_fragment(fragment, replacements, lz4):
    data = run(lz4, '-d', '-c', fragment)
    kept, seen = [], set()
    removed = False
    for name, entry in newc_entries(data):
        if name == b'TRAILER!!!':
            if removed or replacements:
                kept.extend(record for name, record in replacements.items() if name not in seen)
                archive = b''.join([*kept, entry])
                archive += b'\0' * (-len(archive) % 512)
                fragment.write_bytes(run(lz4, '-l', '-12', '-c', input=archive))
            return
        if name.endswith((b'.ko', b'.ko.gz', b'.ko.xz', b'.ko.zst')) or name.startswith(b'lib/modules/'):
            removed = True
            continue
        kept.append(entry)
        seen.add(name)


def stage_modules(stage, module_list, release):
    if release != '6.12' and not release.startswith(('6.12.', '6.12-')):
        raise ValueError(f'Expected a 6.12 kernel release, got {release!r}')
    moddir = stage / 'lib/modules'
    moddir.mkdir(parents=True)
    for line in module_list.read_text().splitlines():
        module = Path(line)
        vermagic = run('modinfo', '-F', 'vermagic', module).decode().split()
        if not vermagic or vermagic[0] != release:
            raise ValueError(f'{module}: vermagic {vermagic} does not match {release}')
        shutil.copyfile(module, moddir / module.name)
    if not any(moddir.glob('*.ko')):
        raise ValueError('No 6.12 first-stage modules in the module list')
    run(sys.executable, Path(__file__).with_name('gen-modules-load.py'), moddir,
        moddir / 'modules.load')
    shutil.copyfile(moddir / 'modules.load', moddir / 'modules.load.recovery')
    paths = sorted(os.fsencode(path.relative_to(stage)) for path in stage.rglob('*'))
    data = run(os.environ.get('CPIO') or 'cpio', '-o', '-H', 'newc', '--null',
               '--owner=0:0', '--quiet', input=b'\0'.join(paths) + b'\0', cwd=stage)
    return {name: entry for name, entry in newc_entries(data) if name != b'TRAILER!!!'}


def restore_avb(template, output):
    with template.open('rb') as source:
        source.seek(-64, os.SEEK_END)
        if source.read(4) != b'AVBf':
            return

    avbtool = os.environ.get('AVBTOOL') or 'avbtool'
    info = run(avbtool, 'info_image', '--image', template).decode()

    def field(name):
        match = re.search(rf'^[ \t]*{name}:[ \t]*(.*)$', info, flags=re.M)
        if not match:
            raise ValueError(f'Missing AVB field {name} in template')
        return match[1].strip()

    descriptors = re.findall(r'^    (\S[^\n]*?):', info.split('Descriptors:\n', 1)[-1], flags=re.M)
    if (descriptors.count('Hash descriptor') != 1 or set(descriptors) - {'Hash descriptor', 'Prop'}
            or field('Algorithm') != 'NONE' or field('Partition Name') != 'vendor_boot'
            or any(flag != '0' for flag in re.findall(r'^\s*Flags:\s*(\d+)$', info, flags=re.M))):
        raise ValueError('Unsupported AVB template. Use the device AVB signing workflow.')
    args = [avbtool, 'add_hash_footer', '--image', output, '--partition_name', 'vendor_boot',
            '--partition_size', str(template.stat().st_size), '--hash_algorithm', field('Hash Algorithm'),
            '--salt', field('Salt'), '--rollback_index', field('Rollback Index'),
            '--rollback_index_location', field('Rollback Index Location')]
    for name, value in re.findall(r"^    Prop: (\S+) -> '(.*)'$", info, flags=re.M):
        args.extend(('--prop', f'{name}:{value}'))
    if args.count('--prop') != descriptors.count('Prop'):
        raise ValueError('Unsupported AVB property in template')
    run(*args)
    print(run(avbtool, 'verify_image', '--image', output).decode(), end='')


def main(template, dtb, module_list, release_file, output):
    if output.resolve() == template.resolve() or (output.exists() and output.samefile(template)):
        raise ValueError('Output must differ from the template')
    with template.open('rb') as source:
        header = source.read(12)
    if header != b'VNDRBOOT\x04\0\0\0':
        raise ValueError('Expected a vendor_boot v4 template')
    data = dtb.read_bytes()
    if len(data) < 40 or struct.unpack_from('>2I', data) != (FDT_MAGIC, len(data)):
        raise ValueError('Expected one raw, complete DTB')

    lz4 = os.environ.get('LZ4') or 'lz4'
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        work = Path(directory)
        unpack = os.environ.get('UNPACK_BOOTIMG') or 'unpack_bootimg'
        args = run(unpack, '--boot_img', template, '--out', work,
                   '--format=mkbootimg', '-0').decode().rstrip('\0').split('\0')
        dtb_section = Path(args[args.index('--dtb') + 1])
        dtb_section.write_bytes(replace_dtb(dtb_section.read_bytes(), data))
        replacements = stage_modules(work / 'stage', module_list, release_file.read_text().strip())
        ramdisk_type = None
        platform = False
        for index, argument in enumerate(args):
            if argument == '--ramdisk_type':
                ramdisk_type = int(args[index + 1], 0)
            if argument == '--vendor_ramdisk_fragment':
                add_modules = ramdisk_type == 1 and not platform
                update_fragment(Path(args[index + 1]), replacements if add_modules else {}, lz4)
                platform |= add_modules
        if not platform:
            raise ValueError('Template has no platform ramdisk fragment')

        result = work / 'vendor_boot.img'
        mkbootimg = os.environ.get('MKBOOTIMG') or 'mkbootimg'
        run(mkbootimg, *args, '--vendor_boot', result)
        subprocess.run([Path(__file__).with_name('pack-vendor-boot-xaga.sh'),
                        'check', result], check=True)
        restore_avb(template, result)
        if result.stat().st_size > int(os.environ.get('CAP_VBOOT', '67108864')):
            raise ValueError('Repacked vendor_boot exceeds the partition capacity')
        result.replace(output)


if __name__ == '__main__':
    try:
        main(*(Path(arg) for arg in sys.argv[1:]))
    except (OSError, ValueError, struct.error, subprocess.CalledProcessError) as error:
        sys.exit(f'Legacy vendor_boot: {error}')
