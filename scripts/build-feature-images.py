#!/usr/bin/env python3
"""Integrate explicit Xaga module replacements without refreshing the shared pool.

All paths in the JSON manifest resolve against --workspace (the checkout's parent
by default). The output directory must not exist. Normal publication additionally
requires ready=true. --baseline-only ignores replacements and uses only the two
pinned images; pass the baseline kernel-only.symvers when checking old images.
No device commands, kernel builds, partition resizing, deletion or pool writes.
"""
import argparse
import collections
import copy
import datetime
import hashlib
import heapq
import io
import json
import os
import pathlib
import re
import shlex
import stat
import struct
import subprocess
import sys
import tarfile
import traceback
import uuid


class Invalid(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Invalid(str(message))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with pathlib.Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def align(size, unit):
    return (size + unit - 1) // unit * unit


def safe_name(name):
    require(isinstance(name, str) and name and '\x00' not in name,
            'Empty or invalid image path')
    require(not name.startswith('/') and '..' not in pathlib.PurePosixPath(name).parts,
            'Unsafe image path: ' + name)
    return name.removeprefix('./')


def module_name(name):
    name = name.removesuffix('.ko')
    require(re.fullmatch(r'[A-Za-z0-9_.+-]+', name), 'Invalid module name: ' + name)
    return name


def canonical(name):
    return module_name(name).replace('-', '_')


class Runner:
    def __init__(self, output):
        self.log = output / 'commands.log'

    def run(self, args, data=None, allowed=()):
        args = [str(x) for x in args]
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False)
        with self.log.open('a') as log:
            log.write('$ ' + shlex.join(args) + '\n')
            log.write('[exit code: %d]\n' % result.returncode)
            if result.stderr:
                log.write(result.stderr.decode(errors='replace') + '\n')
        require(result.returncode == 0 or result.returncode in allowed,
                'Command failed (%d): %s\n%s' %
                (result.returncode, shlex.join(args), result.stderr.decode(errors='replace')))
        return result


def json_write(path, value):
    pathlib.Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


class Cpio:
    """Retain original newc records byte for byte, including all inode metadata."""
    def __init__(self, data):
        self.entries = collections.OrderedDict()
        position = 0
        while position + 110 <= len(data):
            start = position
            magic = data[position:position + 6]
            require(magic in (b'070701', b'070702'), 'Unsupported CPIO at %d' % position)
            fields = [int(data[position + 6 + 8 * i:position + 14 + 8 * i], 16)
                      for i in range(13)]
            namesize = fields[11]
            require(namesize > 0 and data[position + 110 + namesize - 1] == 0,
                    'Invalid CPIO name')
            name = data[position + 110:position + 110 + namesize - 1].decode()
            content_start = align(position + 110 + namesize, 4)
            end = content_start + fields[6]
            require(end <= len(data), 'Truncated CPIO entry: ' + name)
            position = align(end, 4)
            if name == 'TRAILER!!!':
                require(not any(data[position:]), 'Additional CPIO archive or nonzero trailer data')
                return
            normalized = name.removeprefix('./')
            if normalized in ('', '.'):
                require(stat.S_ISDIR(fields[1]), 'Non-directory CPIO root entry')
            else:
                # Stock recovery contains absolute /system records. They are never
                # extracted to the host; preserve their spelling and raw bytes.
                require('..' not in pathlib.PurePosixPath(normalized).parts and '\x00' not in normalized,
                        'Invalid existing CPIO path: ' + name)
            require(normalized not in self.entries, 'Duplicate CPIO entry: ' + normalized)
            require(magic != b'070702' or sum(data[content_start:end]) & 0xffffffff == fields[12],
                    'CPIO checksum mismatch: ' + normalized)
            self.entries[normalized] = {'name': name, 'fields': fields,
                                        'data': data[content_start:end],
                                        'raw': data[start:position], 'magic': magic}
        raise Invalid('Missing CPIO trailer')

    @staticmethod
    def record(name, content, fields, magic=b'070701'):
        namebytes = name.encode() + b'\0'
        fields = list(fields)
        fields[6], fields[11] = len(content), len(namebytes)
        fields[12] = sum(content) & 0xffffffff if magic == b'070702' else 0
        result = magic + ''.join('%08x' % v for v in fields).encode() + namebytes
        result += bytes(-len(result) % 4)
        result += content
        return result + bytes(-len(result) % 4)

    def build(self, replacements, additions):
        chunks = []
        for name, entry in self.entries.items():
            if name in replacements:
                require(stat.S_ISREG(entry['fields'][1]) and entry['fields'][4] == 1,
                        'Cannot replace nonregular/hardlinked CPIO file: ' + name)
                chunks.append(self.record(entry['name'], replacements[name],
                                          entry['fields'], entry['magic']))
            else:
                chunks.append(entry['raw'])
        next_ino = max(e['fields'][0] for e in self.entries.values()) + 1
        for name, (content, template) in additions.items():
            require(name not in self.entries, 'CPIO addition already exists: ' + name)
            fields = list(template)
            fields[0], fields[4] = next_ino, 1
            next_ino += 1
            chunks.append(self.record(name, content, fields))
        chunks.append(self.record('TRAILER!!!', b'', [next_ino, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0]))
        result = b''.join(chunks)
        return result + bytes(-len(result) % 512)


class VendorBoot:
    """Update only the module-bearing fragment; retain DTB, table identity and header."""
    def __init__(self, path, runner):
        self.data = pathlib.Path(path).read_bytes()
        self.runner = runner
        b = self.data
        require(b[:8] == b'VNDRBOOT' and len(b) >= 2128, 'Not vendor_boot v4')
        self.version, self.page = struct.unpack_from('<II', b, 8)
        require(self.version == 4 and self.page >= 2128 and self.page & (self.page - 1) == 0,
                'Only validated vendor_boot v4 layouts are supported')
        self.rd_size = struct.unpack_from('<I', b, 24)[0]
        self.header_size, self.dtb_size = struct.unpack_from('<II', b, 2096)
        self.table_size, self.table_num, self.entry_size, self.bc_size = struct.unpack_from('<4I', b, 2112)
        require(2128 <= self.header_size <= self.page and self.entry_size >= 108 and
                self.table_num > 0 and self.table_size == self.table_num * self.entry_size,
                'Malformed vendor_boot table/header')
        self.rd_start = align(self.header_size, self.page)
        self.dtb_start = self.rd_start + align(self.rd_size, self.page)
        self.table_start = self.dtb_start + align(self.dtb_size, self.page)
        self.bc_start = self.table_start + align(self.table_size, self.page)
        end = self.bc_start + align(self.bc_size, self.page)
        require(end <= len(b), 'Truncated vendor_boot sections')
        self.footer = None
        if b[-64:-60] == b'AVBf':
            magic, major, minor, original, offset, size = struct.unpack_from('>4sIIQQQ', b, len(b) - 64)
            require(major == 1 and end <= original <= offset and size > 0 and
                    offset + size <= len(b) - 64 and b[offset:offset + 4] == b'AVB0',
                    'Malformed vendor_boot AVB footer')
            require(not any(b[end:offset]) and not any(b[offset + size:-64]),
                    'Unrecognized nonzero vendor_boot AVB padding')
            self.footer = {'version_major': major, 'version_minor': minor,
                           'original_image_size': original, 'vbmeta_offset': offset,
                           'vbmeta_size': size, 'vbmeta_sha256': sha(b[offset:offset + size]),
                           'footer_sha256': sha(b[-64:])}
            # A changed ramdisk needs a new AVB signature; do not retain a stale one.
            self.tail = b''
        else:
            require(not any(b[end:]), 'Unknown nonzero vendor_boot tail/footer')
            self.tail = b[end:]
        self.table = bytearray(b[self.table_start:self.table_start + align(self.table_size, self.page)])
        self.fragments = []
        offset = 0
        for i in range(self.table_num):
            size, start, kind = struct.unpack_from('<III', self.table, i * self.entry_size)
            require(start == offset and size > 0 and start + size <= self.rd_size,
                    'Noncontiguous or invalid vendor ramdisk table')
            self.fragments.append(b[self.rd_start + start:self.rd_start + start + size])
            offset += size
        require(offset == self.rd_size, 'Unindexed vendor ramdisk bytes')
        candidates = []
        for i, fragment in enumerate(self.fragments):
            raw = self.decode(fragment)
            archive = Cpio(raw)
            if any(n.startswith('lib/modules/') and n.endswith('.ko') for n in archive.entries):
                candidates.append((i, archive))
        require(len(candidates) == 1, 'Expected one module-bearing vendor ramdisk fragment')
        self.index, self.cpio = candidates[0]

    def decode(self, fragment):
        if fragment.startswith((b'070701', b'070702')):
            return fragment
        if fragment.startswith((b'\x02\x21\x4c\x18', b'\x04\x22\x4d\x18')):
            return self.runner.run(['lz4', '-d', '-c'], fragment).stdout
        if fragment.startswith(b'\x1f\x8b'):
            import gzip
            return gzip.decompress(fragment)
        raise Invalid('Unsupported vendor ramdisk compression')

    def build(self, raw):
        original = self.fragments[self.index]
        if original.startswith(b'\x02\x21\x4c\x18'):
            replacement = self.runner.run(['lz4', '-12', '-l', '-c'], raw).stdout
        elif original.startswith(b'\x04\x22\x4d\x18'):
            replacement = self.runner.run(['lz4', '-12', '-c'], raw).stdout
        elif original.startswith(b'\x1f\x8b'):
            import gzip
            replacement = gzip.compress(raw, compresslevel=9, mtime=0)
        else:
            replacement = raw
        fragments = list(self.fragments)
        fragments[self.index] = replacement
        table = bytearray(self.table)
        offset = 0
        for i, fragment in enumerate(fragments):
            struct.pack_into('<II', table, i * self.entry_size, len(fragment), offset)
            offset += len(fragment)
        header = bytearray(self.data[:self.rd_start])
        struct.pack_into('<I', header, 24, offset)
        ramdisk = b''.join(fragments)
        result = bytes(header) + ramdisk + bytes(-len(ramdisk) % self.page)
        result += self.data[self.dtb_start:self.table_start]
        result += table
        result += self.data[self.bc_start:self.bc_start + align(self.bc_size, self.page)]
        return result + self.tail

    def verify_skeleton(self, other):
        old_header = bytearray(self.data[:self.rd_start])
        new_header = bytearray(other.data[:other.rd_start])
        old_header[24:28] = new_header[24:28] = bytes(4)
        require(old_header == new_header, 'vendor_boot header metadata changed')
        require(self.data[self.dtb_start:self.table_start] ==
                other.data[other.dtb_start:other.table_start], 'vendor_boot DTB changed')
        require(self.data[self.bc_start:self.bc_start + align(self.bc_size, self.page)] ==
                other.data[other.bc_start:other.bc_start + align(other.bc_size, other.page)] and
                self.tail == other.tail, 'Bootconfig/tail changed')
        require(other.footer is None, 'Stale vendor_boot AVB footer retained')
        old_table, new_table = bytearray(self.table), bytearray(other.table)
        for i in range(self.table_num):
            old_table[i * self.entry_size:i * self.entry_size + 8] = bytes(8)
            new_table[i * self.entry_size:i * self.entry_size + 8] = bytes(8)
            if i != self.index:
                require(self.fragments[i] == other.fragments[i], 'Unselected vendor ramdisk changed')
        require(old_table == new_table, 'Vendor ramdisk table identity/board metadata changed')


class BootImage:
    """Parse v4 boot and discard signatures that cannot cover a changed kernel."""
    PAGE = 4096

    def __init__(self, data):
        self.data = data
        require(len(data) >= self.PAGE and data[:8] == b'ANDROID!', 'Not an Android boot image')
        self.kernel_size, self.ramdisk_size, self.os_version, self.header_size = struct.unpack_from('<4I', data, 8)
        self.version = struct.unpack_from('<I', data, 40)[0]
        require(self.version == 4 and self.header_size == 1584, 'Only verified Android boot header v4 is supported')
        self.signature_size = struct.unpack_from('<I', data, 1580)[0]
        self.kernel_start = self.PAGE
        self.ramdisk_start = self.kernel_start + align(self.kernel_size, self.PAGE)
        self.signature_start = self.ramdisk_start + align(self.ramdisk_size, self.PAGE)
        self.end = self.signature_start + align(self.signature_size, self.PAGE)
        require(self.kernel_size > 0 and self.ramdisk_size > 0 and self.end <= len(data), 'Truncated boot image sections')
        self.kernel = data[self.kernel_start:self.kernel_start + self.kernel_size]
        self.ramdisk = data[self.ramdisk_start:self.ramdisk_start + self.ramdisk_size]
        self.signature = data[self.signature_start:self.signature_start + self.signature_size]
        self.footer = None
        if data[-64:-60] == b'AVBf':
            magic, major, minor, original, offset, size = struct.unpack_from('>4sIIQQQ', data, len(data) - 64)
            require(major == 1 and self.end <= original <= offset and size > 0 and offset + size <= len(data) - 64,
                    'Malformed AVB footer')
            require(data[offset:offset + 4] == b'AVB0', 'Missing AVB vbmeta header')
            require(not any(data[self.end:offset]) and not any(data[offset + size:-64]),
                    'Unrecognized nonzero boot AVB padding')
            self.footer = {'version_major': major, 'version_minor': minor,
                           'original_image_size': original, 'vbmeta_offset': offset,
                           'vbmeta_size': size, 'vbmeta_sha256': sha(data[offset:offset + size]),
                           'footer_sha256': sha(data[-64:])}
        else:
            require(not any(data[self.end:]), 'Unrecognized nonzero boot tail; refusing to discard it')
        self.zero_tail_bytes = len(data) - self.end if self.footer is None else 0

    def build(self, compressed):
        header = bytearray(self.data[:self.PAGE])
        struct.pack_into('<I', header, 8, len(compressed))
        struct.pack_into('<I', header, 1580, 0)
        return (bytes(header) + compressed + bytes(-len(compressed) % self.PAGE) +
                self.data[self.ramdisk_start:self.signature_start])

    def verify(self, result):
        before, after = bytearray(self.data[:self.PAGE]), bytearray(result.data[:self.PAGE])
        before[8:12] = after[8:12] = bytes(4)
        before[1580:1584] = after[1580:1584] = bytes(4)
        require(before == after, 'Boot header/OS/cmdline/reserved bytes changed')
        require(self.data[self.ramdisk_start:self.signature_start] ==
                result.data[result.ramdisk_start:result.signature_start], 'Boot ramdisk or its original padding changed')
        require(not result.signature_size and result.footer is None, 'Stale boot signature/footer retained')


def prepare_boot(template_path, image_path, output, runner):
    import gzip
    template_data, image_data = template_path.read_bytes(), image_path.read_bytes()
    require(len(image_data) >= 64 and image_data[56:60] == b'ARMd', 'Expected raw ARM64 Image input')
    template = BootImage(template_data)
    compressed = runner.run(['gzip', '-9', '-n', '-c', image_path]).stdout
    require(compressed.startswith(b'\x1f\x8b') and compressed[4:8] == bytes(4) and
            gzip.decompress(compressed) == image_data, 'gzip -9 -n payload does not match current Image')
    result_data = template.build(compressed)
    require(0 < len(result_data) <= 67108864, 'boot exceeds 67108864-byte partition capacity')
    result = BootImage(result_data)
    template.verify(result)
    require(gzip.decompress(result.kernel) == image_data, 'Repacked boot kernel/Image mismatch')
    path = output / 'boot.img'
    require(not path.exists(), 'Boot output already exists')
    path.write_bytes(result_data)
    unpacked = output / 'verified-boot'
    require(not unpacked.exists(), 'Boot verification directory already exists')
    independent = runner.run(['unpack_bootimg', '--boot_img', path, '--out', unpacked])
    (output / 'boot-unpack.txt').write_bytes(independent.stdout)
    require((unpacked / 'kernel').read_bytes() == compressed and
            gzip.decompress((unpacked / 'kernel').read_bytes()) == image_data,
            'Independent boot unpack kernel/Image mismatch')
    require((unpacked / 'ramdisk').read_bytes() == template.ramdisk, 'Independent boot unpack ramdisk changed')
    require(file_sha(template_path) == sha(template_data) and file_sha(image_path) == sha(image_data),
            'Boot template/Image changed during preparation')
    report = {'status': 'verified', 'template': str(template_path), 'template_sha256': sha(template_data),
              'kernel_image': str(image_path), 'kernel_image_sha256': sha(image_data),
              'kernel_image_bytes': len(image_data), 'compression': 'gzip -9 -n',
              'old_kernel_payload_sha256': sha(template.kernel), 'new_kernel_payload_sha256': sha(compressed),
              'header_version': template.version, 'header_size': template.header_size,
              'os_version_raw': template.os_version,
              'cmdline': template.data[44:1580].split(b'\0', 1)[0].decode(),
              'ramdisk_sha256': sha(template.ramdisk), 'ramdisk_bytes': len(template.ramdisk),
              'template_signature_size': template.signature_size,
              'template_signature_sha256': sha(template.signature) if template.signature_size else None,
              'template_avb_footer': template.footer, 'template_zero_tail_bytes': template.zero_tail_bytes,
              'stale_gki_signature_discarded': bool(template.signature_size),
              'stale_avb_footer_discarded': template.footer is not None, 'signing_performed': False,
              'header_os_cmdline_reserved_preserved': True, 'ramdisk_and_padding_preserved': True,
              'independent_unpack_verified': True,
              'image': {'path': str(path), 'bytes': len(result_data), 'sha256': sha(result_data), 'capacity': 67108864}}
    if template.kernel.startswith(b'\x1f\x8b'):
        old_image = gzip.decompress(template.kernel)
        report['old_kernel_image_sha256'] = sha(old_image)
        report['old_kernel_image_bytes'] = len(old_image)
    json_write(output / 'boot-audit.json', report)
    return report


class Erofs:
    """Read inode ownership/mode/timestamps and inline/shared xattrs without root.

    File decompression remains fsck.erofs's job. Directory blocks are decoded here
    to associate original inodes with paths. Unsupported layouts fail explicitly.
    """
    PREFIX = {1: b'user.', 2: b'system.posix_acl_access',
              3: b'system.posix_acl_default', 4: b'trusted.',
              5: b'lustre.', 6: b'security.'}

    def __init__(self, path):
        self.data = pathlib.Path(path).read_bytes()
        b, s = self.data, 1024
        require(struct.unpack_from('<I', b, s)[0] == 0xe0f5e1e2, 'Not an EROFS image')
        self.block = 1 << b[s + 12]
        self.root = struct.unpack_from('<H', b, s + 14)[0]
        self.build_time, self.build_nsec = struct.unpack_from('<QI', b, s + 24)
        self.meta, self.shared = [v * self.block for v in struct.unpack_from('<II', b, s + 40)]
        self.uuid = str(uuid.UUID(bytes=b[s + 48:s + 64]))
        self.label = b[s + 64:s + 80].split(b'\0', 1)[0].decode()
        self.incompat = struct.unpack_from('<I', b, s + 80)[0]
        require(self.block == 4096 and not self.incompat & ~3,
                'Unsupported EROFS features/block size; refusing metadata loss: %#x' % self.incompat)
        self.entries = {}
        self.walk('.', self.root, set())

    def xattr(self, offset):
        b = self.data
        length, index, vsize = struct.unpack_from('<BBH', b, offset)
        require(index in self.PREFIX, 'Unsupported EROFS xattr prefix: %d' % index)
        end = offset + 4 + length + vsize
        require(end <= len(b), 'Truncated EROFS xattr')
        name = (self.PREFIX[index] + b[offset + 4:offset + 4 + length]).decode()
        return name, b[offset + 4 + length:end], align(end, 4)

    def inode(self, nid):
        b, off = self.data, self.meta + nid * 32
        fmt, icount, mode = struct.unpack_from('<HHH', b, off)
        require(fmt & ~15 == 0, 'Unsupported EROFS inode format')
        extended = fmt & 1
        isize = 64 if extended else 32
        layout = (fmt >> 1) & 7
        if extended:
            size = struct.unpack_from('<Q', b, off + 8)[0]
            uid, gid, mtime, nsec, nlink = struct.unpack_from('<IIQII', b, off + 24)
        else:
            size = struct.unpack_from('<I', b, off + 8)[0]
            nlink = struct.unpack_from('<H', b, off + 6)[0]
            uid, gid = struct.unpack_from('<HH', b, off + 24)
            mtime, nsec = self.build_time, self.build_nsec
        rawaddr = struct.unpack_from('<I', b, off + 16)[0]
        xsize = 12 + 4 * (icount - 1) if icount else 0
        attrs = {}
        if xsize:
            xoff = off + isize
            count = b[xoff + 4]
            require(xsize >= 12 + count * 4, 'Invalid EROFS xattr body')
            for i in range(count):
                shared_id = struct.unpack_from('<I', b, xoff + 12 + 4 * i)[0]
                name, value, _ = self.xattr(self.shared + shared_id * 4)
                require(name not in attrs, 'Duplicate shared xattr')
                attrs[name] = value
            pos = xoff + 12 + count * 4
            while pos < xoff + xsize:
                name, value, pos = self.xattr(pos)
                require(pos <= xoff + xsize and name not in attrs, 'Invalid inline xattr')
                attrs[name] = value
        return {'nid': nid, 'mode': mode, 'uid': uid, 'gid': gid, 'size': size,
                'mtime': mtime, 'mtime_nsec': nsec, 'nlink': nlink, 'xattrs': attrs,
                'rdev': rawaddr if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) else 0,
                '_layout': layout, '_raw': rawaddr, '_inline': off + isize + xsize}

    def flat_data(self, item):
        size, layout = item['size'], item['_layout']
        require(layout in (0, 2), 'Unsupported EROFS compressed/chunked directory')
        if layout == 0:
            start = item['_raw'] * self.block
            return self.data[start:start + size]
        complete = size // self.block * self.block
        start = item['_raw'] * self.block
        tail = item['_inline']
        return self.data[start:start + complete] + self.data[tail:tail + size - complete]

    def walk(self, name, nid, ancestors):
        require(name not in self.entries and nid not in ancestors, 'EROFS directory loop/duplicate')
        item = self.inode(nid)
        self.entries[name] = item
        if not stat.S_ISDIR(item['mode']):
            return
        data = self.flat_data(item)
        require(len(data) == item['size'], 'Truncated EROFS directory')
        for start in range(0, len(data), self.block):
            block = data[start:start + self.block]
            require(len(block) >= 12, 'Invalid EROFS directory block')
            first = struct.unpack_from('<H', block, 8)[0]
            require(first > 0 and first % 12 == 0 and first <= len(block), 'Invalid EROFS dirents')
            count = first // 12
            for i in range(count):
                child, offset = struct.unpack_from('<QH', block, i * 12)
                end = struct.unpack_from('<H', block, (i + 1) * 12 + 8)[0] if i + 1 < count else len(block)
                require(first <= offset < end <= len(block), 'Invalid EROFS name offset')
                leaf = block[offset:end].rstrip(b'\0').decode()
                if leaf in ('.', '..'):
                    continue
                require('/' not in leaf and '\0' not in leaf, 'Invalid EROFS child name')
                path = leaf if name == '.' else name + '/' + leaf
                safe_name(path)
                self.walk(path, child, ancestors | {nid})


def elf_sections(data):
    require(data[:6] == b'\x7fELF\x02\x01', 'Module must be ELF64 little endian')
    require(struct.unpack_from('<HH', data, 16) == (1, 183), 'Module must be AArch64 ET_REL')
    table = struct.unpack_from('<Q', data, 40)[0]
    entrysize, count, names = struct.unpack_from('<HHH', data, 58)
    require(entrysize == 64 and count > 0 and names < count, 'Invalid ELF section table')
    headers = [struct.unpack_from('<IIQQQQIIQQ', data, table + i * 64) for i in range(count)]
    nh = headers[names]
    strings = data[nh[4]:nh[4] + nh[5]]
    result = {}
    for i, h in enumerate(headers):
        name = strings[h[0]:].split(b'\0', 1)[0].decode()
        require(name not in result or name == '', 'Duplicate ELF section: ' + name)
        result[name] = (i, h, data[h[4]:h[4] + h[5]] if h[1] != 8 else b'')
    return result, headers


def module_info(path, runner):
    data = path.read_bytes()
    sections, headers = elf_sections(data)
    require('.symtab' in sections and '.modinfo' in sections, 'Missing ELF module metadata: ' + str(path))
    info = collections.defaultdict(list)
    for field in sections['.modinfo'][2].split(b'\0'):
        if b'=' in field:
            key, value = field.split(b'=', 1)
            info[key.decode()].append(value.decode())
    require(len(info['vermagic']) == 1 and len(info['name']) == 1, 'Missing/ambiguous module identity')
    require(canonical(info['name'][0]) == canonical(path.stem), 'ELF name/filename mismatch: ' + str(path))
    sh = sections['.symtab'][1]
    symdata = sections['.symtab'][2]
    namesh = headers[sh[6]]
    strings = data[namesh[4]:namesh[4] + namesh[5]]
    strong, weak = set(), set()
    for pos in range(0, len(symdata), sh[9]):
        name, binding, _, index, _, _ = struct.unpack_from('<IBBHQQ', symdata, pos)
        if index == 0 and binding >> 4 in (1, 2):
            symbol = strings[name:].split(b'\0', 1)[0].decode()
            (strong if binding >> 4 == 1 else weak).add(symbol)
    def values(option):
        result = runner.run(['modprobe', option, path], allowed=(1,))
        if result.returncode:
            require(option == '--show-exports' and b'No data available' in result.stderr,
                    'Unable to read actual module metadata: ' + str(path))
        found = {}
        for line in result.stdout.decode().splitlines():
            fields = line.split()
            require(len(fields) == 2 and fields[1] not in found, 'Malformed/duplicate module CRC record')
            found[fields[1]] = int(fields[0], 16)
        return found
    versions, exports = values('--dump-modversions'), values('--show-exports')
    require(strong <= versions.keys(), {'module': path.stem, 'unversioned_strong_imports': sorted(strong - versions.keys())})
    alloc = {name: {'sha256': sha(content), 'size': h[5], 'type': h[1], 'flags': h[2]}
             for name, (_, h, content) in sections.items() if h[2] & 2}
    return {'sha256': sha(data), 'bytes': len(data), 'name': info['name'][0],
            'vermagic': info['vermagic'][0], 'imports': versions, 'exports': exports,
            'strong_undefined': sorted(strong), 'weak_undefined': sorted(weak),
            'aliases': info['alias'], 'softdeps': info['softdep'], 'modinfo': dict(info),
            'alloc_sections': alloc,
            'debug_sections': sorted(n for n in sections if n.startswith(('.debug', '.zdebug')))}


def read_core(path):
    core = {}
    lines = []
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == 'vmlinux':
            require(fields[1] not in core, 'Duplicate vmlinux export: ' + fields[1])
            core[fields[1]] = int(fields[0], 16)
            lines.append(line)
    require(core, 'No vmlinux exports in ' + str(path))
    return core, '\n'.join(lines) + '\n'


def stable_topo(names, graph, priority):
    names = set(names)
    rank = {name: i for i, name in enumerate(dict.fromkeys(priority + sorted(names)))}
    degree = {n: len(graph[n] & names) for n in names}
    successors = collections.defaultdict(set)
    for n in names:
        for dependency in graph[n] & names:
            successors[dependency].add(n)
    ready = [(rank[n], n) for n in names if degree[n] == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        _, name = heapq.heappop(ready)
        order.append(name)
        for child in successors[name]:
            degree[child] -= 1
            if degree[child] == 0:
                heapq.heappush(ready, (rank[child], child))
    require(len(order) == len(names), {'dependency_cycle': sorted(n for n, d in degree.items() if d)})
    position = {n: i for i, n in enumerate(order)}
    require(all(position[d] < position[n] for n in names for d in graph[n] & names), 'Invalid topological order')
    return order


def audit_stage(label, names, modules, core, extra_edges):
    providers = collections.defaultdict(list)
    for symbol, crc in core.items():
        providers[symbol].append(('vmlinux', crc))
    for name in names:
        for symbol, crc in modules[name]['exports'].items():
            providers[symbol].append((name, crc))
    issues = [{'issue': 'duplicate_export', 'symbol': s, 'providers': v}
              for s, v in providers.items() if len(v) != 1]
    graph = {n: set() for n in names}
    checks = 0
    for name in sorted(names):
        for symbol, crc in modules[name]['imports'].items():
            checks += 1
            available = providers.get(symbol, [])
            if not available:
                issues.append({'issue': 'missing_symbol', 'module': name, 'symbol': symbol})
            elif len(available) == 1:
                owner, actual = available[0]
                if actual != crc:
                    issues.append({'issue': 'crc_mismatch', 'module': name, 'symbol': symbol,
                                   'expected': crc, 'provider': owner, 'actual': actual})
                if owner not in ('vmlinux', name):
                    graph[name].add(owner)
    for before, after in extra_edges:
        if after in names:
            if before not in names:
                issues.append({'issue': 'required_order_provider_missing', 'before': before, 'after': after})
            else:
                graph[after].add(before)
    return {'name': label, 'modules': len(names), 'imports_checked': checks, 'issues': issues,
            'dependencies': {n: sorted(v) for n, v in sorted(graph.items())}}, graph


def load_names(data):
    values = [module_name(x.strip()) for x in data.decode().splitlines()
              if x.strip() and not x.lstrip().startswith('#')]
    require(len(values) == len(set(values)), 'Duplicate module in modules.load')
    return values


def module_metadata(order, modules, graph, local, compatibility=()):
    def dependency_line(name, target):
        return name + '.ko:' + ''.join(' ' + d + '.ko' for d in sorted(graph[target] & local)) + '\n'
    deps = ''.join(dependency_line(n, n) for n in order)
    aliases = ''.join('alias %s %s\n' % (alias, name)
                      for name in order for alias in modules[name]['aliases'])
    for entry in compatibility:
        deps += dependency_line(entry['alias'], entry['target'])
        aliases += 'alias %s %s\nalias %s.ko %s\n' % (entry['alias'], entry['target'],
                                                           entry['alias'], entry['target'])
    softdeps = ''.join('softdep %s %s\n' % (name, value)
                       for name in order for value in modules[name]['softdeps'])
    return {'modules.load': ('\n'.join(order) + '\n').encode(),
            'modules.dep': deps.encode(), 'modules.alias': aliases.encode(),
            'modules.softdep': softdeps.encode()}


def validate_module_aliases(entries, android, second):
    real = set(android) | set(second)
    identities = {canonical(n) for n in real}
    seen, result = set(), []
    for entry in entries:
        alias, target = module_name(entry['alias']), module_name(entry['target'])
        require(target in real, 'Module alias target is absent: ' + target)
        require(canonical(alias) not in identities and canonical(alias) not in seen,
                'Module alias collides with another real module or alias: ' + alias)
        stage = 'stage1' if target in android else 'stage2'
        require(entry.get('stage', stage) == stage, 'Module alias must target a real module in the same stage')
        seen.add(canonical(alias))
        result.append({'alias': alias, 'target': target, 'stage': stage})
    return result


def metadata_json(entries):
    return {name: {k: ({n: v.hex() for n, v in value.items()} if k == 'xattrs' else value)
                   for k, value in item.items() if not k.startswith('_')}
            for name, item in sorted(entries.items())}


def write_erofs_tar(path, entries, content):
    seen = {}
    with tarfile.open(path, 'w', format=tarfile.PAX_FORMAT, encoding='utf-8', errors='surrogateescape') as archive:
        for name in sorted(entries, key=lambda n: (len(pathlib.PurePosixPath(n).parts), n)):
            item = entries[name]
            mode = item['mode']
            info = tarfile.TarInfo(name)
            info.uid, info.gid, info.mode = item['uid'], item['gid'], stat.S_IMODE(mode)
            info.uname = info.gname = ''
            info.mtime = item['mtime']
            info.pax_headers = {'mtime': '%d.%09d' % (item['mtime'], item['mtime_nsec'])}
            info.pax_headers.update({'SCHILY.xattr.' + key: value.decode('utf-8', 'surrogateescape')
                                     for key, value in item['xattrs'].items()})
            if stat.S_ISDIR(mode):
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif stat.S_ISLNK(mode):
                info.type, info.linkname = tarfile.SYMTYPE, content[name].decode()
                archive.addfile(info)
            elif stat.S_ISREG(mode):
                nid = item.get('nid')
                if nid is not None and nid in seen:
                    info.type, info.linkname = tarfile.LNKTYPE, seen[nid]
                    archive.addfile(info)
                else:
                    if nid is not None:
                        seen[nid] = name
                    info.size = len(content[name])
                    archive.addfile(info, io.BytesIO(content[name]))
            elif stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
                device = item['rdev']
                info.devmajor = (device >> 8) & 0xfff
                info.devminor = (device & 0xff) | ((device >> 12) & 0xfff00)
                info.type = tarfile.CHRTYPE if stat.S_ISCHR(mode) else tarfile.BLKTYPE
                archive.addfile(info)
            elif stat.S_ISFIFO(mode):
                info.type = tarfile.FIFOTYPE
                archive.addfile(info)
            else:
                raise Invalid('Unsupported EROFS file type: ' + name)


def main(args):
    workspace = args.workspace.resolve()
    manifest_path = args.manifest.resolve()
    manifest_data = manifest_path.read_bytes()
    spec = json.loads(manifest_data)
    tracked_inputs = {str(manifest_path): sha(manifest_data)}
    require(spec.get('schema_version') == 1, 'Unsupported publication schema')
    require(args.baseline_only or args.audit_only or spec.get('ready') is True,
            'Publication is not ready; wait for Lead final module source list and ready instruction')
    output = args.output.resolve()
    require(not output.exists(), 'Output directory already exists: ' + str(output))
    output.mkdir(parents=True)
    args._created_output = True
    runner = Runner(output)
    json_write(output / 'input-manifest.json', spec)
    def resolve(value):
        path = pathlib.Path(value)
        return (path if path.is_absolute() else workspace / path).resolve()
    provenance = []
    if not args.baseline_only and spec.get('provenance'):
        destination = output / 'provenance'
        destination.mkdir()
        for index, entry in enumerate(spec['provenance']):
            path = resolve(entry['path'])
            data = path.read_bytes()
            actual_sha = sha(data)
            require(actual_sha == entry['sha256'], 'Pinned provenance SHA mismatch: ' + str(path))
            snapshot = destination / ('%02d-' % index + path.name)
            snapshot.write_bytes(data)
            tracked_inputs[str(path)] = actual_sha
            provenance.append({'source': str(path), 'snapshot': str(snapshot), 'sha256': actual_sha})
    baseline = spec['baseline']
    boot_path, dlkm_path = resolve(baseline['vendor_boot']), resolve(baseline['vendor_dlkm'])
    for path, expected in [(boot_path, baseline['vendor_boot_sha256']),
                           (dlkm_path, baseline['vendor_dlkm_sha256'])]:
        require(file_sha(path) == expected, 'Pinned baseline SHA mismatch: ' + str(path))
        require(not path.is_relative_to(output), 'Output overlaps an input')
    symvers = resolve(str(args.symvers) if args.symvers else spec['kernel']['symvers'])
    symvers_sha = file_sha(symvers)
    core, coretext = read_core(symvers)
    (output / 'kernel-only.symvers').write_text(coretext)
    release_path = resolve(str(args.release_file) if args.release_file else spec['kernel']['release_file'])
    release_data = release_path.read_bytes()
    release = release_data.decode().strip()
    tracked_inputs[str(release_path)] = sha(release_data)
    if not args.baseline_only and not spec.get('validation_only'):
        for key in ('config', 'image'):
            if spec['kernel'].get(key):
                path = resolve(spec['kernel'][key])
                tracked_inputs[str(path)] = file_sha(path)
    require(release, 'Empty kernel release')
    boot_inputs, dtbo_reference = None, None
    if not args.baseline_only and not spec.get('validation_only'):
        if spec.get('boot'):
            boot_spec = spec['boot']
            template_path, image_path = resolve(boot_spec['template']), resolve(boot_spec['image'])
            template_sha, image_sha = file_sha(template_path), file_sha(image_path)
            require(template_sha == boot_spec['template_sha256'], 'Pinned boot template SHA mismatch')
            if boot_spec.get('image_sha256'):
                require(image_sha == boot_spec['image_sha256'], 'Pinned kernel Image SHA mismatch')
            require(not spec['kernel'].get('image') or resolve(spec['kernel']['image']) == image_path,
                    'Boot Image and publication kernel Image inputs differ')
            tracked_inputs[str(template_path)], tracked_inputs[str(image_path)] = template_sha, image_sha
            boot_inputs = (template_path, image_path)
        if spec.get('dtbo_reference'):
            reference = spec['dtbo_reference']
            path = resolve(reference['path'])
            actual_sha = file_sha(path)
            require(actual_sha == reference['sha256'], 'Pinned unchanged dtbo SHA mismatch')
            tracked_inputs[str(path)] = actual_sha
            dtbo_reference = {'path': str(path), 'sha256': actual_sha, 'bytes': path.stat().st_size, 'rebuilt': False}
    vb = VendorBoot(boot_path, runner)
    cpio = vb.cpio
    first = {module_name(pathlib.PurePosixPath(n).name): entry['data']
             for n, entry in cpio.entries.items() if n.startswith('lib/modules/') and n.endswith('.ko')
             and stat.S_ISREG(entry['fields'][1])}
    baseline_aliases = []
    for name, entry in cpio.entries.items():
        if name.startswith('lib/modules/') and name.endswith('.ko') and stat.S_ISLNK(entry['fields'][1]):
            target = entry['data'].decode()
            require('/' not in target and target.endswith('.ko'), 'Unsupported baseline module symlink: ' + name)
            baseline_aliases.append({'alias': pathlib.PurePosixPath(name).name, 'target': target, 'stage': 'stage1'})
    require(first and all('lib/modules/' + n + '.ko' in cpio.entries for n in first),
            'Nested/empty first-stage modules are unsupported')
    android = load_names(cpio.entries['lib/modules/modules.load']['data'])
    recovery = load_names(cpio.entries['lib/modules/modules.load.recovery']['data'])
    require(set(android) == set(first) and set(recovery) <= set(android), 'Invalid baseline stage1 sets')
    dlkm = Erofs(dlkm_path)
    old_root = output / 'baseline-dlkm-root'
    runner.run(['fsck.erofs', '--extract=' + str(old_root), '--no-preserve', dlkm_path])
    second = {module_name(pathlib.PurePosixPath(n).name): (old_root / n).read_bytes()
              for n, item in dlkm.entries.items() if n.startswith('lib/modules/') and n.endswith('.ko')
              and stat.S_ISREG(item['mode'])}
    for name, item in dlkm.entries.items():
        if name.startswith('lib/modules/') and name.endswith('.ko') and stat.S_ISLNK(item['mode']):
            target = os.readlink(old_root / name)
            require('/' not in target and target.endswith('.ko'), 'Unsupported baseline module symlink: ' + name)
            baseline_aliases.append({'alias': pathlib.PurePosixPath(name).name, 'target': target, 'stage': 'stage2'})
    require(second and all('lib/modules/' + n + '.ko' in dlkm.entries for n in second),
            'Nested/empty second-stage modules are unsupported')
    second_order = load_names((old_root / 'lib/modules/modules.load').read_bytes())
    require(set(second_order) == set(second), 'Invalid baseline stage2 modules.load')
    sources = {}
    for name in set(first) & set(second):
        require(first[name] == second[name], 'Conflicting baseline cross-stage duplicate: ' + name)
    duplicate_names = sorted(set(first) & set(second))
    base_union = set(first) | set(second)
    raw = dict(second)
    raw.update(first)
    for name in raw:
        sources[name] = {'kind': 'baseline_stage1' if name in first else 'baseline_stage2',
                         'sha256': sha(raw[name])}
    additions = {'android': [], 'recovery': []} if args.baseline_only else spec.get('first_stage', {})
    android += [module_name(n) for n in additions.get('android', []) if module_name(n) not in android]
    recovery += [module_name(n) for n in additions.get('recovery', []) if module_name(n) not in recovery]
    replacements = [] if args.baseline_only else spec.get('modules', [])
    seen = set()
    source_dirs = [resolve(p) for p in spec.get('source_dirs', [])] + [resolve(str(p)) for p in args.source_dir]
    for entry in replacements:
        name = module_name(entry['name'])
        require(name not in seen, 'Duplicate module replacement input: ' + name)
        seen.add(name)
        if entry.get('source'):
            source = resolve(entry['source'])
        else:
            matches = [p for directory in source_dirs for p in directory.rglob(name + '.ko') if p.is_file()]
            require(len(matches) == 1, {'module': name, 'ambiguous_or_missing_sources': [str(p) for p in matches]})
            source = matches[0].resolve()
        require(source.name == name + '.ko' and source.is_file(), 'Invalid module source: ' + str(source))
        raw[name] = source.read_bytes()
        if entry.get('sha256'):
            require(sha(raw[name]) == entry['sha256'], 'Replacement SHA mismatch: ' + name)
        sources[name] = {'kind': 'replacement' if name in base_union else 'addition',
                         'path': str(source), 'sha256': sha(raw[name])}
        stage = entry.get('stage', 'preserve' if name in base_union else 'stage2')
        require(stage in ('preserve', 'stage1', 'stage2'), 'Unknown stage: ' + stage)
        require(not (stage == 'stage2' and name in first), 'Cannot demote a baseline first-stage module: ' + name)
        if stage == 'stage1' and name not in android:
            android.append(name)
        if entry.get('recovery') and name not in recovery:
            recovery.append(name)
    require(set(recovery) <= set(android) <= raw.keys(), 'Unknown or non-Android recovery module selection')
    selected_second = set(raw) - set(android)
    compatibility = validate_module_aliases(baseline_aliases + ([] if args.baseline_only else spec.get('module_aliases', [])),
                                            set(android), selected_second)
    first_aliases = [a for a in compatibility if a['stage'] == 'stage1']
    second_aliases = [a for a in compatibility if a['stage'] == 'stage2']
    require(base_union <= set(android) | selected_second, 'A baseline module was lost')
    required = spec.get('baseline_required', {}) if args.baseline_only else spec.get('required', {})
    for label, actual in [('stage1_android', set(android)), ('stage1_recovery', set(recovery)),
                          ('stage2', selected_second)]:
        expected = {module_name(n) for n in required.get(label, [])}
        require(expected <= actual, {'stage': label, 'required_modules_missing': sorted(expected - actual)})
    if not args.baseline_only:
        expected = {module_name(n) for n in required.get('replaced', [])}
        require(expected <= seen, {'required_replacements_missing': sorted(expected - seen)})
    identities = collections.defaultdict(list)
    for name in raw:
        identities[canonical(name)].append(name)
    require(all(len(v) == 1 for v in identities.values()), 'Duplicate normalized module identities')
    source_changes = {
        'explicit_source_count': len(seen),
        'added': sorted(n for n in seen if n not in base_union),
        'replaced': sorted(n for n in seen if n in base_union),
        'stage1_android_sources': sorted(seen & set(android)),
        'stage1_recovery_sources': sorted(seen & set(recovery)),
        'stage2_sources': sorted(seen & selected_second),
        'baseline_promoted_to_stage1': sorted((set(android) - set(first)) & base_union)}
    source_changes['added_count'] = len(source_changes['added'])
    source_changes['replaced_count'] = len(source_changes['replaced'])
    original = output / 'input-modules'
    prepared = output / 'stripped-modules'
    original.mkdir()
    prepared.mkdir()
    modules = {}
    reference = None
    for index, (name, data) in enumerate(sorted(raw.items())):
        before, after = original / (name + '.ko'), prepared / (name + '.ko')
        before.write_bytes(data)
        old = module_info(before, runner)
        runner.run(['llvm-strip', '--strip-debug', before, '-o', after])
        info = module_info(after, runner)
        for key in ('name', 'vermagic', 'imports', 'exports', 'strong_undefined', 'weak_undefined',
                    'modinfo', 'alloc_sections'):
            require(old[key] == info[key], 'strip-debug changed module %s metadata %s' % (name, key))
        require(not info['debug_sections'], 'Module still has debug sections: ' + name)
        require(info['vermagic'].split()[0] == release, 'Kernel release/vermagic mismatch: ' + name)
        reference = reference or info['vermagic']
        require(info['vermagic'] == reference, 'Mixed module vermagic: ' + name)
        info['source'] = sources[name]
        info['input_sha256'] = sha(data)
        modules[name] = info
        if index % 40 == 0:
            print('MODULES_CHECKED', index + 1, '/', len(raw), flush=True)
    edges = [] if args.baseline_only else [[module_name(n) for n in edge] for edge in spec.get('order_constraints', [])]
    require(all(len(edge) == 2 and edge[0] != edge[1] for edge in edges), 'Invalid order constraints')
    audits = {}
    graphs = {}
    for label, names in [('stage1_android', set(android)), ('stage1_recovery', set(recovery)),
                          ('android_union', set(raw))]:
        audits[label], graphs[label] = audit_stage(label, names, modules, core, edges)
    report = {'mode': 'baseline_validation' if args.baseline_only else
                     ('candidate_audit' if args.audit_only and not spec.get('ready') else
                      ('tool_validation' if spec.get('validation_only') else 'feature_publication')),
              'input_description': spec.get('description', ''), 'input_files': tracked_inputs,
              'provenance': provenance, 'source_changes': source_changes,
              'kernel_release': release, 'vermagic': reference, 'kernel_symvers': str(symvers),
              'kernel_symvers_sha256': symvers_sha, 'core_exports': len(core),
              'baseline_stage1': len(first), 'baseline_stage2': len(second),
              'baseline_cross_stage_duplicates_removed_from_dlkm': duplicate_names,
              'baseline_modules_retained': len(base_union), 'compatibility_aliases': compatibility,
              'stages': audits, 'modules': modules}
    json_write(output / 'module-audit.json', report)
    require(not any(a['issues'] for a in audits.values()), 'Actual ELF closure failed; see module-audit.json')
    android = stable_topo(android, graphs['stage1_android'], android)
    recovery = stable_topo(recovery, graphs['stage1_recovery'], recovery)
    second_order = stable_topo(selected_second, graphs['android_union'], second_order)
    combined = android + second_order
    position = {n: i for i, n in enumerate(combined)}
    require(all(position[d] < position[n] for n in raw for d in graphs['android_union'][n]),
            'Two-stage concatenated load order is not topological')
    orders = {'android': android, 'recovery': recovery, 'stage2': second_order}
    json_write(output / 'orders.json', orders)
    for label, order in orders.items():
        (output / (label + '.load')).write_text('\n'.join(order) + '\n')
    if args.audit_only:
        verify_inputs(sources, symvers, symvers_sha, boot_path, dlkm_path, baseline, tracked_inputs)
        summary = {'status': 'audit_passed', 'images_built': False, 'mode': report['mode'],
                   'module_counts': {key: len(value) for key, value in orders.items()},
                   'stages': {key: {field: value[field] for field in ('modules', 'imports_checked', 'issues')}
                              for key, value in audits.items()},
                   'kernel_symvers_sha256': symvers_sha, 'input_files': tracked_inputs,
                   'compatibility_aliases': compatibility, 'source_changes': source_changes,
                   'provenance': provenance, 'orders': orders}
        json_write(output / 'result.json', summary)
        print(json.dumps({key: value for key, value in summary.items() if key != 'orders'}, indent=2), flush=True)
        return
    first_content = module_metadata(android, modules, graphs['stage1_android'], set(android), first_aliases)
    first_content['modules.load.recovery'] = ('\n'.join(recovery) + '\n').encode()
    first_content.update({n + '.ko': (prepared / (n + '.ko')).read_bytes() for n in android})
    cpio_replace, cpio_add = {}, {}
    template = list(cpio.entries['lib/modules/modules.load']['fields'])
    template[1], template[4] = stat.S_IFREG | 0o644, 1
    for filename, content in first_content.items():
        name = 'lib/modules/' + filename
        if name in cpio.entries:
            cpio_replace[name] = content
        else:
            cpio_add[name] = (content, template)
    for entry in first_aliases:
        name = 'lib/modules/' + entry['alias'] + '.ko'
        target = (entry['target'] + '.ko').encode()
        if name in cpio.entries:
            require(stat.S_ISLNK(cpio.entries[name]['fields'][1]) and cpio.entries[name]['data'] == target,
                    'Conflicting baseline CPIO module alias: ' + name)
        else:
            fields = list(template)
            fields[1] = stat.S_IFLNK | 0o777
            cpio_add[name] = (target, fields)
    if not args.baseline_only:
        for addition in spec.get('ramdisk_files', []):
            name = safe_name(addition['path'])
            require(not name.startswith('lib/modules/'), 'Use module inputs for module paths')
            source = resolve(addition['source'])
            data = source.read_bytes()
            tracked_inputs[str(source)] = sha(data)
            if name in cpio.entries:
                require(cpio.entries[name]['data'] == data, 'Working baseline nonmodule data cannot be replaced: ' + name)
                continue
            parent = str(pathlib.PurePosixPath(name).parent)
            require(parent in cpio.entries and stat.S_ISDIR(cpio.entries[parent]['fields'][1]),
                    'New ramdisk file parent is absent: ' + parent)
            fields = list(template)
            fields[1] = stat.S_IFREG | int(addition.get('mode', 0o644))
            cpio_add[name] = (data, fields)
    raw_cpio = cpio.build(cpio_replace, cpio_add)
    (output / 'vendor_ramdisk.cpio').write_bytes(raw_cpio)
    image = vb.build(raw_cpio)
    require(0 < len(image) <= 67108864, 'vendor_boot exceeds 67108864-byte partition capacity')
    boot_result = output / 'vendor_boot.img'
    boot_result.write_bytes(image)
    verified = VendorBoot(boot_result, runner)
    vb.verify_skeleton(verified)
    require(verified.decode(verified.fragments[verified.index]) == raw_cpio, 'Final ramdisk decompression mismatch')
    actual = verified.cpio.entries
    require(set(actual) == set(cpio.entries) | set(cpio_add), 'Final CPIO entry set mismatch')
    unchanged = 0
    for name, entry in cpio.entries.items():
        if name in cpio_replace:
            expected = list(entry['fields'])
            expected[6] = len(cpio_replace[name])
            expected[12] = sum(cpio_replace[name]) & 0xffffffff if entry['magic'] == b'070702' else 0
            require(actual[name]['fields'] == expected and actual[name]['data'] == cpio_replace[name],
                    'Final CPIO replacement metadata mismatch: ' + name)
        else:
            require(actual[name]['raw'] == entry['raw'], 'Preserved CPIO record changed: ' + name)
            unchanged += 1
    for name, (data, _) in cpio_add.items():
        require(actual[name]['data'] == data, 'Final CPIO addition mismatch: ' + name)
    require({pathlib.PurePosixPath(n).stem for n, entry in actual.items() if n.startswith('lib/modules/')
             and n.endswith('.ko') and stat.S_ISREG(entry['fields'][1])} == set(android),
            'Final first-stage module set mismatch')
    # Read all original EROFS metadata from the image, never from host extraction.
    desired = copy.deepcopy(dlkm.entries)
    content = {}
    for name, item in desired.items():
        path = old_root / name
        if stat.S_ISREG(item['mode']):
            content[name] = path.read_bytes()
        elif stat.S_ISLNK(item['mode']):
            content[name] = os.readlink(path).encode()
    for name in list(desired):
        if name.startswith('lib/modules/') and name.endswith('.ko') and stat.S_ISREG(desired[name]['mode']):
            del desired[name]
            content.pop(name, None)
        elif name.startswith('lib/modules/modules.') and name.endswith('.bin'):
            raise Invalid('Unsupported stale binary module index in baseline: ' + name)
    filetemplate = copy.deepcopy(dlkm.entries['lib/modules/modules.load'])
    filetemplate.pop('nid', None)
    filetemplate['nlink'], filetemplate['mode'] = 1, stat.S_IFREG | 0o644
    second_content = module_metadata(second_order, modules, graphs['android_union'], selected_second, second_aliases)
    second_content.update({n + '.ko': (prepared / (n + '.ko')).read_bytes() for n in second_order})
    for filename, data in second_content.items():
        name = 'lib/modules/' + filename
        item = copy.deepcopy(dlkm.entries.get(name, filetemplate))
        item.pop('nid', None)
        item['nlink'], item['size'] = 1, len(data)
        desired[name], content[name] = item, data
    for entry in second_aliases:
        name = 'lib/modules/' + entry['alias'] + '.ko'
        target = (entry['target'] + '.ko').encode()
        if name in desired:
            require(stat.S_ISLNK(desired[name]['mode']) and content[name] == target,
                    'Conflicting baseline EROFS module alias: ' + name)
        else:
            item = copy.deepcopy(filetemplate)
            item['mode'], item['size'] = stat.S_IFLNK | 0o777, len(target)
            desired[name], content[name] = item, target
    json_write(output / 'baseline-erofs-metadata.json', metadata_json(dlkm.entries))
    json_write(output / 'expected-erofs-metadata.json', metadata_json(desired))
    tarpath = output / 'vendor-dlkm-root.tar'
    write_erofs_tar(tarpath, desired, content)
    dlkm_result = output / 'vendor_dlkm.img'
    command = ['mkfs.erofs', '-z', 'lz4hc,9', '-b', '4096', '-T', str(dlkm.build_time),
               '--mkfs-time', '--preserve-mtime', '-U', dlkm.uuid,
               '--mount-point=/vendor_dlkm', '--tar=f']
    if dlkm.label:
        command += ['-L', dlkm.label]
    runner.run(command + [dlkm_result, tarpath])
    require(0 < dlkm_result.stat().st_size <= 22355968, 'vendor_dlkm exceeds 22355968-byte partition capacity')
    verify_root = output / 'verified-dlkm-root'
    runner.run(['fsck.erofs', '--extract=' + str(verify_root), '--no-preserve', dlkm_result])
    actual_erofs = Erofs(dlkm_result)
    require(set(actual_erofs.entries) == set(desired), 'Final EROFS entry set mismatch')
    preserved_files = 0
    for name, expected in desired.items():
        actual_item = actual_erofs.entries[name]
        for key in ('mode', 'uid', 'gid', 'mtime', 'mtime_nsec', 'xattrs', 'rdev', 'nlink'):
            require(actual_item[key] == expected[key], 'EROFS metadata changed: %s %s' % (name, key))
        if stat.S_ISREG(expected['mode']):
            require((verify_root / name).read_bytes() == content[name], 'EROFS file data changed: ' + name)
        elif stat.S_ISLNK(expected['mode']):
            require(os.readlink(verify_root / name).encode() == content[name], 'EROFS symlink changed: ' + name)
        if not name.startswith('lib/modules/'):
            preserved_files += 1
    require({pathlib.PurePosixPath(n).stem for n, item in actual_erofs.entries.items()
             if n.startswith('lib/modules/') and n.endswith('.ko') and stat.S_ISREG(item['mode'])} == selected_second,
            'Final second-stage module set mismatch')
    json_write(output / 'verified-erofs-metadata.json', metadata_json(actual_erofs.entries))
    # Re-extract actual final first-stage .ko bytes and audit both image sets again.
    final_modules = output / 'final-image-modules'
    final_modules.mkdir()
    final_info = {}
    for name in sorted(raw):
        data = actual['lib/modules/' + name + '.ko']['data'] if name in android else (verify_root / 'lib/modules' / (name + '.ko')).read_bytes()
        path = final_modules / (name + '.ko')
        path.write_bytes(data)
        info = module_info(path, runner)
        require(info['sha256'] == modules[name]['sha256'] and not info['debug_sections'], 'Final module hash/debug mismatch: ' + name)
        final_info[name] = info
    for entry in compatibility:
        name, target = 'lib/modules/' + entry['alias'] + '.ko', entry['target']
        if entry['stage'] == 'stage1':
            require(stat.S_ISLNK(actual[name]['fields'][1]) and actual[name]['data'] == (target + '.ko').encode(),
                    'Final first-stage alias target mismatch: ' + name)
            require(sha(actual['lib/modules/' + target + '.ko']['data']) == modules[target]['sha256'],
                    'Final first-stage alias ELF mismatch: ' + name)
        else:
            path, realpath = verify_root / name, verify_root / 'lib/modules' / (target + '.ko')
            require(path.is_symlink() and os.readlink(path) == target + '.ko' and path.resolve() == realpath.resolve(),
                    'Final second-stage alias target mismatch: ' + name)
            require(file_sha(path) == modules[target]['sha256'], 'Final second-stage alias ELF mismatch: ' + name)
        require(entry['alias'] not in combined and entry['alias'] not in recovery, 'Compatibility alias was added to a load list')
    final_audits = {}
    for label, names in [('stage1_android', set(android)), ('stage1_recovery', set(recovery)), ('android_union', set(raw))]:
        final_audits[label], _ = audit_stage(label, names, final_info, core, edges)
    json_write(output / 'final-image-audit.json', final_audits)
    require(not any(a['issues'] for a in final_audits.values()), 'Final image ELF closure failed')
    boot_report = prepare_boot(*boot_inputs, output, runner) if boot_inputs else None
    verify_inputs(sources, symvers, symvers_sha, boot_path, dlkm_path, baseline, tracked_inputs)
    images = {name: {'path': str(path), 'bytes': path.stat().st_size,
                     'sha256': file_sha(path), 'capacity': cap}
              for name, path, cap in [('vendor_boot', boot_result, 67108864), ('vendor_dlkm', dlkm_result, 22355968)]}
    if boot_report:
        images['boot'] = boot_report['image']
    result = {'status': 'verified', 'mode': report['mode'],
              'input_description': spec.get('description', ''), 'input_files': tracked_inputs,
              'provenance': provenance, 'source_changes': source_changes,
              'created_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'images': images, 'module_counts': {key: len(value) for key, value in orders.items()},
              'baseline': baseline, 'kernel_symvers_sha256': symvers_sha, 'kernel_release': release,
              'preserved_cpio_records': unchanged, 'preserved_erofs_nonmodule_entries': preserved_files,
              'cpio_dtb_header_table_bootconfig_preserved': True, 'erofs_uid_gid_mode_xattrs_selinux_preserved': True,
              'all_baseline_modules_retained': True, 'compatibility_aliases': compatibility,
              'flashing_performed': False,
              'boot_or_dtbo_built': bool(boot_report), 'boot_built': bool(boot_report),
              'boot_audit': boot_report, 'dtbo_built': False, 'dtbo_reference': dtbo_reference,
              'runtime_validation': 'not performed',
              'baseline_cross_stage_duplicates_removed_from_dlkm': duplicate_names}
    json_write(output / 'result.json', result)
    (output / 'SHA256SUMS').write_text(''.join(v['sha256'] + '  ' + key + '.img\n' for key, v in images.items()))
    print(json.dumps(result, indent=2), flush=True)


def verify_inputs(sources, symvers, symvers_sha, boot_path, dlkm_path, baseline, tracked_inputs):
    # A racing build/config change cannot turn this run into a successful publication.
    for path, expected in tracked_inputs.items():
        require(file_sha(path) == expected, 'Input file changed during publication: ' + path)
    require(file_sha(symvers) == symvers_sha, 'Kernel symvers changed during publication')
    require(file_sha(boot_path) == baseline['vendor_boot_sha256'] and
            file_sha(dlkm_path) == baseline['vendor_dlkm_sha256'], 'Baseline images changed during publication')
    for name, entry in sources.items():
        if 'path' in entry:
            require(file_sha(entry['path']) == entry['sha256'], 'Module source changed during publication: ' + name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--workspace', type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[2])
    parser.add_argument('--manifest', type=pathlib.Path, default=pathlib.Path(__file__).with_name('xaga-feature-publication.json'))
    parser.add_argument('--output', type=pathlib.Path, required=True, help='New isolated directory; never overwritten')
    parser.add_argument('--symvers', type=pathlib.Path, help='Override kernel symvers; only vmlinux providers are used')
    parser.add_argument('--release-file', type=pathlib.Path, help='Override kernel.release input')
    parser.add_argument('--source-dir', action='append', type=pathlib.Path, default=[], help='Extra explicit-module search path')
    parser.add_argument('--baseline-only', action='store_true', help='Build pinned baseline only, ignoring new module inputs')
    parser.add_argument('--audit-only', action='store_true', help='Audit/strip/order only; do not build images')
    arguments = parser.parse_args()
    try:
        main(arguments)
    except Exception as error:
        if getattr(arguments, '_created_output', False):
            failure = {'status': 'failed', 'error': str(error), 'exception': type(error).__name__}
            json_write(arguments.output / 'failure.json', failure)
        traceback.print_exc()
        sys.exit(1)
