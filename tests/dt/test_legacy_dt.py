#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
import hashlib
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPARE = ROOT / 'scripts/dt-compare.py'
TABLE = ROOT / 'scripts/mkdtimg.py'


class LegacyDeviceTreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def run_cmd(self, *args):
        return subprocess.run(args, text=True, capture_output=True)

    def dtc(self, name, source):
        dts = self.directory / f'{name}.dts'
        dtb = self.directory / f'{name}.dtb'
        dts.write_text('/dts-v1/;\n' + source)
        subprocess.run(['dtc', '-q', '-@', '-o', dtb, dts], check=True)
        return dtb

    def test_provider_renumbering(self):
        template = '/ {{ clock {{ phandle = <{}>; #clock-cells = <1>; }}; device {{ clocks = <{} 3>; }}; }};'
        a = self.dtc('a', template.format(5, 5))
        b = self.dtc('b', template.format(9, 9))
        self.assertEqual(self.run_cmd(sys.executable, COMPARE, 'compare', a, b).returncode, 0)
        c = self.dtc('c', template.format(9, 8))
        missing = self.run_cmd(sys.executable, COMPARE, 'compare', a, c)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('unresolved phandle', missing.stdout + missing.stderr)

    def test_reference_clobber(self):
        base = self.dtc('base', '/ { bus: bus { clock: clock { #clock-cells = <0>; }; }; keep { clocks = <&clock>; }; };')
        ov = self.dtc('overlay', '/plugin/; &bus { local: clock { #clock-cells = <0>; }; x { clocks = <&local>; }; };')
        result = self.run_cmd(sys.executable, COMPARE, 'merge', base, ov, '--strict')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('phandle overwrite', result.stdout + result.stderr)

    def test_bad_local_fixup(self):
        base = self.dtc('base', '/ { bus: bus {}; };')
        ov = self.dtc('overlay', '/plugin/; &bus { a: a {}; b { remote-endpoint = <&a>; }; };')
        subprocess.run(['fdtput', '-t', 'x', ov, '/__local_fixups__/fragment@0/__overlay__/b',
                        'remote-endpoint', '4'], check=True)
        result = self.run_cmd(sys.executable, COMPARE, 'merge', base, ov)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('out-of-bounds fixup', result.stdout + result.stderr)

    def test_duplicate_graph_port(self):
        blob = self.dtc('graph', '/ { dsi { ports { port { endpoint {}; }; port@0 { reg = <0>; endpoint {}; }; }; }; };')
        result = self.run_cmd(sys.executable, COMPARE, 'validate', blob)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('duplicate graph port', result.stdout + result.stderr)

    def test_dt_table_extraction_and_order(self):
        a = self.dtc('a', '/plugin/; &{/} { step = <1>; };')
        b = self.dtc('b', '/plugin/; &{/} { step = <2>; };')
        base = self.dtc('base', '/ {};')
        image = self.directory / 'stock.img'
        extracted = self.directory / 'extracted'
        merged = self.directory / 'merged.dtb'
        subprocess.run(['python3', TABLE, 'create', '-o', image, a, b], check=True)
        original = hashlib.sha256(image.read_bytes()).hexdigest()
        result = self.run_cmd('python3', TABLE, 'dump', image, '--extract', extracted)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(a.read_bytes(), (extracted / 'entry-0.dtbo').read_bytes())
        ambiguous = self.run_cmd(sys.executable, COMPARE, 'merge', base, image)
        self.assertNotEqual(ambiguous.returncode, 0)
        self.assertIn('explicit --index', ambiguous.stdout + ambiguous.stderr)
        result = self.run_cmd(sys.executable, COMPARE, 'merge', base, image, '--index', '1',
                              '--index', '0', '--merged', merged)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(subprocess.check_output(['fdtget', '-t', 'u', merged, '/', 'step'],
                                                 text=True).strip(), '1')
        self.assertEqual(original, hashlib.sha256(image.read_bytes()).hexdigest())
        truncated = self.directory / 'bad.img'
        truncated.write_bytes(image.read_bytes()[:-1])
        self.assertNotEqual(self.run_cmd('python3', TABLE, 'dump', truncated).returncode, 0)


if __name__ == '__main__':
    unittest.main()
