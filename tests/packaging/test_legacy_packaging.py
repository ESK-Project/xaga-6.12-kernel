#!/usr/bin/env python3
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / 'scripts/pack-vendor-boot-xaga.sh'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, **kwargs).stdout


class LegacyPackagingTest(unittest.TestCase):
    def test_v4_fragments_bootconfig_and_hash(self):
        with tempfile.TemporaryDirectory() as work:
            self.check_template(Path(work), wrapped=False)

    def test_stock_dt_table_is_preserved(self):
        with tempfile.TemporaryDirectory() as work:
            self.check_template(Path(work), wrapped=True)

    def check_template(self, work, wrapped):
        stage, source, dtb = (work / name for name in ('platform', 'source', 'base'))
        (stage / 'lib/modules').mkdir(parents=True)
        (stage / 'lib/modules/old.ko').write_text('5.10')
        (stage / 'lib/modules/modules.load').write_text('old.ko\n')
        (stage / 'fstab.mt6895').write_text('stock fstab')
        archive = run('cpio', '-o', '-H', 'newc', cwd=stage,
                      input=b'lib\nlib/modules\nlib/modules/old.ko\n'
                      b'lib/modules/modules.load\nfstab.mt6895\n')
        platform = work / 'platform.lz4'
        platform.write_bytes(run('lz4', '-l', '-c', input=archive))
        recovery = work / 'recovery.lz4'
        archive = run('cpio', '-o', '-H', 'newc', cwd=stage, input=b'fstab.mt6895\n')
        recovery.write_bytes(run('lz4', '-l', '-c', input=archive))
        bootconfig = work / 'bootconfig'
        bootconfig.write_bytes(b'androidboot.serialconsole=0\n')
        stock_dtb = run('dtc', '-I', 'dts', '-O', 'dtb', input=b'/dts-v1/; / {};')
        source.write_bytes(stock_dtb)
        if wrapped:
            table = struct.pack('>16I', 0xd7b7ab1e, len(stock_dtb) + 64, 32, 32, 1, 32, 2048, 0,
                                len(stock_dtb), 64, 0xab, 4, 5, 6, 7, 8)
            source.write_bytes(table + stock_dtb)
        dtb.write_bytes(run('dtc', '-I', 'dts', '-O', 'dtb',
                            input=b'/dts-v1/; / { data = "6.12"; };'))
        template = work / 'stock.img'
        run('mkbootimg', '--header_version', '4', '--vendor_boot', template,
            '--vendor_cmdline', 'bootconfig stock=1', '--board', 'xaga',
            '--dtb', source, '--vendor_bootconfig', bootconfig,
            '--ramdisk_type', '1', '--ramdisk_name', '', '--board_id0', '1',
            '--vendor_ramdisk_fragment', platform, '--ramdisk_type', '2',
            '--ramdisk_name', 'recovery', '--board_id15', '0xb1',
            '--vendor_ramdisk_fragment', recovery)
        run('avbtool', 'add_hash_footer', '--image', template, '--partition_name',
            'vendor_boot', '--partition_size', '1048576', '--prop', 'test:value')
        original = template.read_bytes()
        module = work / 'xaga.ko'
        run('cc', '-c', '-x', 'c', '-o', module, '-', input=b'const char vermagic[] '
            b'__attribute__((section(".modinfo"))) = "vermagic=6.12-test SMP";\n'
            b'struct version { unsigned long crc; char name[56]; };\n'
            b'const struct version versions[] __attribute__((section("__versions"))) = '
            b'{{ 1, "module_layout" }};\n')
        run('objcopy', '--alt-machine-code=183', module)
        stage1, release = work / 'stage1.files', work / 'kernel.release'
        stage1.write_text(f'{module}\n')
        release.write_text('6.12-test\n')
        output = work / 'vendor_boot.img'
        run(PACK, 'legacy', template, dtb, stage1, release, output)
        self.assertEqual(template.read_bytes(), original)
        run('avbtool', 'verify_image', '--image', output)
        self.assertIn(b'Prop: test ->', run('avbtool', 'info_image', '--image', output))
        self.assertEqual(output.stat().st_size, len(original))
        self.assertFalse((work / 'dtbo.img').exists())

        out = work / 'vi'
        run('unpack_bootimg', '--boot_img', output, '--out', out)
        repacked_dtb = (out / 'dtb').read_bytes()
        if wrapped:
            new_table = struct.unpack_from('>16I', repacked_dtb)
            self.assertEqual(new_table[2:8], (32, 32, 1, 32, 2048, 0))
            self.assertEqual(new_table[9:], (64, 0xab, 4, 5, 6, 7, 8))
            self.assertEqual(new_table[1], len(repacked_dtb))
            self.assertEqual(new_table[8], len(dtb.read_bytes()))
            repacked_dtb = repacked_dtb[64:]
        self.assertEqual(repacked_dtb, dtb.read_bytes())
        self.assertEqual((out / 'bootconfig').read_bytes(), bootconfig.read_bytes())
        self.assertEqual((out / 'vendor_ramdisk01').read_bytes(), recovery.read_bytes())
        plain = run('lz4', '-d', '-c', out / 'vendor_ramdisk00')
        listing = run('cpio', '-it', '--quiet', input=plain)
        self.assertIn(b'fstab.mt6895', listing)
        self.assertIn(b'lib/modules/xaga.ko', listing)
        self.assertNotIn(b'old.ko', plain)
        self.assertEqual(output.read_bytes()[:24], original[:24])
        self.assertEqual(output.read_bytes()[28:2100], original[28:2100])
        self.assertEqual(output.read_bytes()[2104:2128], original[2104:2128])
        args = run('unpack_bootimg', '--boot_img', output, '--out', out, '--format=mkbootimg')
        self.assertIn(b'--board_id0 0x00000001', args)
        self.assertIn(b'--board_id15 0x000000b1', args)

        release.write_text('6.12-mismatch\n')
        failed = subprocess.run([PACK, 'legacy', template, dtb, stage1, release, output],
                                capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn(b'vermagic', failed.stderr)


if __name__ == '__main__':
    unittest.main()
