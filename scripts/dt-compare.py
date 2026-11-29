#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Inspect and compare Xaga DTBs and audit overlays before applying them."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

from mkdtimg import DT_TABLE_MAGIC, FDT_MAGIC, entry_payload, read_table


SPECIFIERS = {
    'clocks': '#clock-cells',
    'assigned-clocks': '#clock-cells',
    'assigned-clock-parents': '#clock-cells',
    'cooling-device': '#cooling-cells',
    'dmas': '#dma-cells',
    'interconnects': '#interconnect-cells',
    'interrupts-extended': '#interrupt-cells',
    'io-channels': '#io-channel-cells',
    'iommus': '#iommu-cells',
    'mboxes': '#mbox-cells',
    'msi-parent': '#msi-cells',
    'mux-controls': '#mux-control-cells',
    'performance-domains': '#performance-domain-cells',
    'phys': '#phy-cells',
    'power-domains': '#power-domain-cells',
    'pwms': '#pwm-cells',
    'resets': '#reset-cells',
    'sound-dai': '#sound-dai-cells',
    'thermal-sensors': '#thermal-sensor-cells',
}
REFERENCE_LISTS = set('''
    cpu cpu-idle-states cpus interrupt-parent memory-region nvmem-cells
    operating-points-v2 pd-others protected-memory-allocator remote-endpoint
    required-opps shmem hw-voter-regmap mmsys-config mmsys_config mm-mutex
    mediatek,apu-power mediatek,apusys_power mediatek,ccd mediatek,ccu-rproc
    mediatek,ccu_rproc mediatek,ccu_rproc1 mediatek,emi-reg mediatek,gce
    mediatek,hcp mediatek,imgsys_fw mediatek,infracfg mediatek,iommu_banks
    mediatek,larb mediatek,larbs mediatek,mailbox-gce mediatek,miukp-reg
    mediatek,miumpu-reg mediatek,mml mediatek,smi mediatek,vcu
'''.split())
STRING_PROPERTIES = set('''
    bootargs compatible default-state device_type label model name status
    maximum-speed phy_type dr_mode enable-method regulator-name xaga,dt-ver
'''.split())
CELL_PROPERTIES = set('''
    alloc-ranges alignment assigned-clock-rates clock-frequency
    interrupt-map-mask pinmux ranges reg size spi-max-frequency
    spi-cs-setup-delay-ns spi-cs-hold-delay-ns spi-cs-inactive-delay-ns
    svp-region-based-size svp-page-based-size temperature-lookup-table
'''.split())
# These legacy vendor bindings carry GPIO specifiers despite their spelling.
GPIO_PROPERTIES = set('''
    gpio gpios fpc,gpio_irq ln8000_irq_gpio mt6375_control_gpio qcom,nq-clkreq
    qcom,nq-firm qcom,nq-irq qcom,nq-ven sc8551_irq_gpio sc8561_irq_gpio
'''.split())
FIXED_SPECIFIERS = {'gpio-ranges': 3, 'mediatek,syscon-wakeup': 2}
METADATA = ('/__symbols__', '/__fixups__', '/__local_fixups__')


def cells(data):
    if len(data) % 4:
        raise ValueError(f'{len(data)} bytes cannot form 32-bit cells')
    return struct.unpack(f'>{len(data) // 4}I', data)


def one_cell(data):
    value, = cells(data)
    return value


def strings(data):
    if not data or data[-1]:
        raise ValueError('invalid NUL-terminated string list')
    return data[:-1].decode('utf-8').split('\0')


def one_string(data):
    value, = strings(data)
    return value


def parent(path):
    return path.rpartition('/')[0] or '/'


def join(path, child):
    return path.rstrip('/') + '/' + child


def subtree(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


class Tree:
    def __init__(self, blob):
        if len(blob) < 40:
            raise ValueError('truncated FDT')
        (magic, total, position, stringoff, reserveoff, version, _, _,
         stringsize, structsize) = struct.unpack_from('>10I', blob)
        end = position + structsize
        stringend = stringoff + stringsize
        if not (magic == FDT_MAGIC and version >= 17
                and 40 <= reserveoff <= position <= end <= stringoff <= stringend <= total <= len(blob)):
            raise ValueError('invalid FDT header or section bounds')
        self.reserved = []
        while reserveoff + 16 <= position:
            pair = struct.unpack_from('>2Q', blob, reserveoff)
            if pair == (0, 0):
                break
            self.reserved.append(pair)
            reserveoff += 16
        else:
            raise ValueError('unterminated FDT reserve map')

        self.nodes = {}
        self.handles = {}
        self.path_handles = {}
        stack = []
        while position + 4 <= end:
            token = struct.unpack_from('>I', blob, position)[0]
            position += 4
            if token == 1:
                limit = blob.index(b'\0', position, end)
                name = blob[position:limit].decode('utf-8')
                if '/' in name or bool(name) != bool(stack):
                    raise ValueError('invalid FDT node name')
                path = join(stack[-1], name) if stack else '/'
                if path in self.nodes:
                    raise ValueError(f'duplicate node {path}')
                stack.append(path)
                self.nodes[path] = {}
                position = (limit + 4) & ~3
            elif token == 2 and stack:
                stack.pop()
            elif token == 3 and stack and position + 8 <= end:
                length, offset = struct.unpack_from('>2I', blob, position)
                position += 8
                start = stringoff + offset
                if start >= stringend or position + length > end:
                    raise ValueError('FDT property outside section bounds')
                name = blob[start:blob.index(b'\0', start, stringend)].decode('utf-8')
                properties = self.nodes[stack[-1]]
                if name in properties:
                    raise ValueError(f'duplicate property {stack[-1]}:{name}')
                properties[name] = blob[position:position + length]
                position = (position + length + 3) & ~3
            elif token == 4:
                continue
            elif token == 9 and not stack and '/' in self.nodes:
                break
            else:
                raise ValueError(f'invalid FDT structure token {token}')
        else:
            raise ValueError('unterminated FDT structure')

        for path, properties in self.nodes.items():
            if any(subtree(path, node) for node in METADATA):
                continue
            values = {one_cell(properties[key]) for key in ('phandle', 'linux,phandle')
                      if key in properties}
            if values:
                if len(values) != 1 or values & {0, 0xffffffff}:
                    raise ValueError(f'{path}: invalid or conflicting phandle properties')
                value = values.pop()
                if value in self.handles:
                    raise ValueError(f'duplicate phandle {value:#x} on {path} and {self.handles[value]}')
                self.handles[value] = path
                self.path_handles[path] = value

    def resolve(self, value):
        if value not in self.handles:
            raise ValueError(f'unresolved phandle {value:#x}')
        return self.handles[value]

    def interrupt_parent(self, path):
        seen = set()
        while path not in seen:
            seen.add(path)
            override = self.nodes[path].get('interrupt-parent')
            path = self.resolve(one_cell(override)) if override else parent(path)
            if '#interrupt-cells' in self.nodes[path]:
                return path
        raise ValueError('no interrupt provider or interrupt-parent cycle')


def read_tree(path):
    return Tree(path.read_bytes())


def fixups(base, overlay):
    external = overlay.nodes.get('/__fixups__', {})
    symbols = base.nodes.get('/__symbols__', {})
    locations = {}
    missing = sorted(set(external) - set(symbols))
    if missing:
        raise ValueError('missing base symbols: ' + ' '.join(missing))

    def add(node, name, offset, target=None):
        key = node, name, offset
        prop = overlay.nodes.get(node, {}).get(name)
        if prop is None or not 0 <= offset <= len(prop) - 4:
            raise ValueError(f'out-of-bounds fixup {node}:{name}:{offset}')
        # Offsets are byte offsets and must not overlap other patch locations.
        if any((node, name, offset + shift) in locations for shift in range(-3, 4)):
            raise ValueError(f'overlapping fixup {node}:{name}:{offset}')
        value = struct.unpack_from('>I', prop, offset)[0]
        if target is not None and value != 0xffffffff:
            raise ValueError(f'bad external fixup placeholder {node}:{name}:{offset} ({value:#x})')
        locations[key] = (target or overlay.resolve(value), target is None)

    for label, refs in external.items():
        target = one_string(symbols[label])
        if target not in base.path_handles:
            raise ValueError(f'base symbol {label} points to {target} without a phandle')
        for ref in strings(refs):
            node, name, offset = ref.rsplit(':', 2)
            add(node, name, int(offset), target)

    local = '/__local_fixups__'
    before = len(locations)
    for path, props in overlay.nodes.items():
        if subtree(path, local):
            node = path.removeprefix(local) or '/'
            if node not in overlay.nodes:
                raise ValueError(f'local fixups refer to missing node {node}')
            for name, data in props.items():
                for offset in cells(data):
                    add(node, name, offset)
    print(f'Fixups: {len(external)} external symbols, {before} external offsets, '
          f'{len(locations) - before} local offsets')
    return locations


def audit_overlay(base, overlay):
    refs = fixups(base, overlay)
    fragments = {}
    for path, props in overlay.nodes.items():
        if parent(path) != '/' or join(path, '__overlay__') not in overlay.nodes:
            continue
        if 'target' in props:
            value = one_cell(props['target'])
            if (path, 'target', 0) in refs:
                target, local = refs[path, 'target', 0]
                if local:
                    raise ValueError(f'{path} targets a node created by the overlay')
            else:
                target = base.resolve(value)
        elif 'target-path' in props:
            target = one_string(props['target-path'])
        else:
            raise ValueError(f'{path} has no target')
        if target not in base.nodes:
            raise ValueError(f'{path} targets absent base node {target}')
        fragments[join(path, '__overlay__')] = target

    def relocate(path):
        for fragment, target in fragments.items():
            if subtree(path, fragment):
                return target.rstrip('/') + path.removeprefix(fragment) or '/'
        return path

    seen = set(base.path_handles)
    clashes = []
    for path in overlay.path_handles:
        destination = relocate(path)
        if path == destination:
            continue
        if destination in seen:
            clashes.append(f'phandle overwrite at {destination} via {path}')
        seen.add(destination)
    # Later fragments may intentionally override a property already fixed up.
    # Keep only offsets from its last write when validating the merged output.
    by_property = {}
    for (path, name, offset), (target, local) in refs.items():
        by_property.setdefault((path, name), {})[offset] = relocate(target) if local else target
    expected = {}
    for path, properties in overlay.nodes.items():
        destination = relocate(path)
        if destination != path:
            for name in properties:
                expected[destination, name] = by_property.get((path, name), {})
    return clashes, expected


def check_merged_fixups(tree, expected):
    errors = []
    for (path, name), offsets in expected.items():
        for offset, target in offsets.items():
            try:
                data = tree.nodes[path][name]
                found = tree.resolve(struct.unpack_from('>I', data, offset)[0])
                if found != target:
                    raise ValueError(f'points to {found} instead of {target}')
            except (KeyError, ValueError, struct.error) as exc:
                errors.append(f'merged fixup {path}:{name}:{offset}: {exc}')
    return errors


def specifiers(tree, data, size, allow_null=False):
    values = cells(data)
    result = []
    index = 0
    while index < len(values):
        handle = values[index]
        if allow_null and handle == 0:
            result.append([None, []])
            index += 1
            continue
        target = tree.resolve(handle)
        count = size(target)
        end = index + 1 + count
        if end > len(values):
            raise ValueError(f'truncated specifier for {target}, needs {count} argument cells')
        result.append([target, list(values[index + 1:end])])
        index = end
    return result


def decode_property(tree, path, name, data):
    compatible = tree.nodes[path].get('compatible', b'').split(b'\0')
    vendor_reference = (
        path == '/mtk_lpm' and name in ('constraints', 'irq-remain', 'resource-ctrl', 'spm-cond')
        or path.startswith('/mtk_lpm/irq-remain-list/') and name == 'target'
        or path == '/sound' and name in ('mediatek,headset-codec', 'mediatek,platform')
        or path.startswith('/connfem@') and name == 'parts'
        or path.startswith('/soc/mdp@') and re.fullmatch(
            r'mdp-(?:opp|(?:aal|color|fg|hdr|rdma|rsz|tdshp|wrot)[0-9]+)', name)
    )
    if vendor_reference or name in ('aal-dre3', 'inlinerot', 'mediatek,imgsys-cmdq'):
        return ['references', [tree.resolve(value) for value in cells(data)]]
    if name == 'pwm-supply' and b'mediatek,irtx-pwm' in compatible:
        return ['strings', strings(data)]
    if name == 'mediatek,smi-supply' and b'mediatek,smi-pd' not in compatible:
        return ['specifiers', specifiers(tree, data, lambda _: 1)]
    if name == 'mediatek,larb' and any(b'-mml_' in value for value in compatible):
        return ['specifiers', specifiers(tree, data, lambda _: 1)]
    if name in FIXED_SPECIFIERS:
        return ['specifiers', specifiers(tree, data, lambda _: FIXED_SPECIFIERS[name])]
    if (name in SPECIFIERS or name in GPIO_PROPERTIES
            or name.startswith('GPIO_') or name.endswith(('-gpios', '-gpio'))):
        width = SPECIFIERS.get(name, '#gpio-cells')

        def arg_count(target):
            provider = tree.nodes[target]
            cell = provider.get(width)
            if name == 'interconnects':
                cell = provider.get('#mtk-interconnect-cells', cell)
            if cell is None and (name == 'msi-parent' or
                                 (name == 'phys' and b'mediatek,dp_tx\0'
                                  in provider.get('compatible', b''))):
                return 0
            if cell is None:
                raise ValueError(f'{target} is missing {width}')
            return one_cell(cell)

        allow_null = name in ('assigned-clocks', 'assigned-clock-parents') or width == '#gpio-cells'
        return ['specifiers', specifiers(tree, data, arg_count, allow_null)]
    if name in REFERENCE_LISTS or name.endswith('-supply') or re.fullmatch(r'pinctrl-\d+', name):
        return ['references', [tree.resolve(value) for value in cells(data)]]
    if name == 'interrupts':
        target = tree.interrupt_parent(path)
        stride = one_cell(tree.nodes[target]['#interrupt-cells'])
        values = cells(data)
        if not stride or len(values) % stride:
            raise ValueError(f'interrupt specifier width does not match {target} ({stride} cells)')
        return ['interrupts', target, [list(values[i:i + stride])
                                       for i in range(0, len(values), stride)]]
    if path == '/aliases' or name in STRING_PROPERTIES or name.endswith('-names'):
        return ['strings', strings(data)]
    if not data:
        return ['empty']
    if (name in CELL_PROPERTIES or (name.startswith('#') and name.endswith('-cells'))
            or name.endswith(('-microvolt', '-microamp', '-delay-ns'))):
        return ['cells', list(cells(data))]
    return ['bytes', data.hex()]


def graph_errors(tree, normalized):
    slots = {}
    links = {}
    for path, props in normalized.items():
        name = path.rsplit('/', 1)[1].split('@')[0]
        if name not in ('port', 'endpoint'):
            continue
        owner = parent(path)
        if name == 'port' and owner.endswith('/ports'):
            owner = parent(owner)
        slot = owner, name, tuple(cells(tree.nodes[path].get('reg', b'\0' * 4)))
        if slot in slots:
            yield f'duplicate graph {name}: ' + ' and '.join(sorted((slots[slot], path)))
        slots[slot] = path
        if name == 'endpoint' and 'remote-endpoint' in props:
            _, targets = props['remote-endpoint']
            if len(targets) != 1:
                yield f'{path}: remote-endpoint needs one phandle'
            else:
                links[path] = targets[0]
    for path, target in links.items():
        if links.get(target) == path:
            continue
        # Xaga's two panel inputs share one LK-selected controller output.
        panel = re.fullmatch(r'(/soc/dsi@14017000)/panel([12])@0/port/endpoint', path)
        if panel:
            controller, index = panel.groups()
            alternative = f'{controller}/panel{3 - int(index)}@0/port/endpoint'
            outputs = {f'{controller}/ports/{port}/endpoint' for port in ('port', 'port@0')}
            if (target in outputs and links.get(target) == alternative
                    and links.get(alternative) == target):
                continue
        yield f'non-reciprocal graph endpoint {path} -> {target}'


def number(values):
    result = 0
    for value in values:
        result = (result << 32) | value
    return result


def reserved_errors(tree):
    regions = []
    root = tree.nodes.get('/reserved-memory', {})
    address_cells = one_cell(root.get('#address-cells', b'\x00\x00\x00\x02'))
    size_cells = one_cell(root.get('#size-cells', b'\x00\x00\x00\x01'))
    width = address_cells + size_cells
    for path, props in tree.nodes.items():
        if parent(path) != '/reserved-memory' or not enabled(tree, path):
            continue
        try:
            if 'reg' in props:
                values = cells(props['reg'])
                if not width or not values or len(values) % width:
                    raise ValueError('malformed reg address/size tuple')
                for i in range(0, len(values), width):
                    start = number(values[i:i + address_cells])
                    size = number(values[i + address_cells:i + width])
                    if size:
                        regions.append((start, start + size, path))
            elif 'size' in props:
                if len(cells(props['size'])) != size_cells:
                    raise ValueError('malformed dynamic region size')
                if 'alloc-ranges' in props and (not width or len(cells(props['alloc-ranges'])) % width):
                    raise ValueError('malformed alloc-ranges address/size tuple')
        except ValueError as exc:
            yield f'{path}: {exc}'
    regions.sort()
    for i, (start, end, path) in enumerate(regions):
        for next_start, next_end, next_path in regions[i + 1:]:
            if next_start >= end:
                break
            yield (f'reserved memory overlap {path} ({start:#x}-{end:#x}) and '
                   f'{next_path} ({next_start:#x}-{next_end:#x})')


def enabled(tree, path):
    while True:
        if tree.nodes[path].get('status', b'okay\0') not in (b'okay\0', b'ok\0'):
            return False
        if path == '/':
            return True
        path = parent(path)


def normalize(tree):
    normalized = {}
    errors = []
    for path, properties in tree.nodes.items():
        if any(subtree(path, node) for node in METADATA):
            continue
        out = {}
        for name, data in properties.items():
            if name in ('phandle', 'linux,phandle'):
                continue
            try:
                out[name] = decode_property(tree, path, name, data)
            except (KeyError, ValueError) as exc:
                errors.append(f'{path}:{name}: {exc}')
                out[name] = ['invalid', data.hex()]
        normalized[path] = out
    for label, data in tree.nodes.get('/__symbols__', {}).items():
        target = one_string(data)
        if target not in tree.nodes:
            errors.append(f'stale symbol {label} -> {target}')
    errors.extend(graph_errors(tree, normalized))
    errors.extend(reserved_errors(tree))
    return normalized, sorted(errors)


def compare(reference, candidate):
    a, a_errors = normalize(reference)
    b, b_errors = normalize(candidate)
    changed = {}
    for path in sorted(a.keys() & b.keys()):
        props = {}
        for name in sorted(a[path].keys() | b[path].keys()):
            old, new = a[path].get(name), b[path].get(name)
            if old != new:
                props[name] = [old, new]
        active = [enabled(reference, path), enabled(candidate, path)]
        if props or active[0] != active[1]:
            changed[path] = {'properties': props, 'enabled': active}
    return {
        'added': {path: {'properties': b[path], 'enabled': enabled(candidate, path)}
                  for path in sorted(b.keys() - a.keys())},
        'removed': {path: {'properties': a[path], 'enabled': enabled(reference, path)}
                    for path in sorted(a.keys() - b.keys())},
        'changed': changed,
        'reference_errors': a_errors,
        'candidate_errors': b_errors,
        'memreserve_changed': reference.reserved != candidate.reserved,
        'memreserve': [reference.reserved, candidate.reserved],
    }


def report_comparison(report, path=None):
    print(f"Nodes added: {len(report['added'])}, removed: {len(report['removed'])}, "
          f"changed: {len(report['changed'])}, "
          f"memreserve changed: {report['memreserve_changed']}")
    for key in ('reference_errors', 'candidate_errors'):
        report_errors(report[key], key)
    if path:
        path.write_text(json.dumps(report, indent=2) + '\n')
        print(f'Comparison written to {path}')
    else:
        for name in ('added', 'removed', 'changed'):
            for node, detail in report[name].items():
                props = ' '.join(detail['properties']) if name == 'changed' else ''
                print(f'{name} {node} {props}'.rstrip())
    return bool(report['candidate_errors'] or report['added'] or report['removed']
                or report['changed'] or report['memreserve_changed'])


def report_errors(errors, label):
    for fault in errors:
        print(f'{label}: {fault}', file=sys.stderr)


def read_overlays(path, indices):
    data = path.read_bytes()
    if len(data) >= 4 and struct.unpack_from('>I', data)[0] == DT_TABLE_MAGIC:
        header, entries = read_table(data)
        if not indices:
            if len(entries) != 1:
                raise ValueError('specify explicit --index arguments in LK order for a multi-entry DT table')
            indices = [0]
        if any(index < 0 or index >= len(entries) for index in indices):
            raise ValueError('DT table index out of range')
        print(f'{path}: {len(entries)} DT table entries, version {header[-1]}, '
              f'SHA-256 {hashlib.sha256(data).hexdigest()}')
        print('Apply DT table indices in order: ' + ','.join(map(str, indices)))
        for index in indices:
            entry = entries[index]
            print(f'Entry {index}: id={entry[2]:#x}, rev={entry[3]:#x}, '
                  f'custom/flags={" ".join(hex(value) for value in entry[4:])}')
        return data, [entry_payload(data, header[-1], entries[index]) for index in indices]
    if indices:
        raise ValueError('--index requires an Android DT table')
    return data, [data]


def merge(args):
    original, overlays = read_overlays(args.overlay, args.index)
    for output in (args.merged, args.ufdt_merged, args.report):
        if output and (output.resolve() in {args.base.resolve(), args.overlay.resolve()}
                       or (output.exists() and (output.samefile(args.base)
                                                or output.samefile(args.overlay)))):
            raise ValueError('output aliases an input DT image')
    if args.ufdt_merged and not args.ufdt:
        raise ValueError('--ufdt-merged requires --ufdt')
    if args.report and not args.ufdt:
        raise ValueError('merge --report requires --ufdt')
    strict_failure = False
    try:
        with tempfile.TemporaryDirectory(prefix='xaga-dt-') as tmp:
            directory = Path(tmp)
            engines = [(args.fdtoverlay, 'libfdt')]
            if args.ufdt:
                engines.append((args.ufdt, 'libufdt'))
            results = {}
            for command, label in engines:
                current = args.base
                for index, data in enumerate(overlays):
                    part = directory / f'overlay-{index}.dtbo'
                    part.write_bytes(data)
                    before = read_tree(current)
                    hazards, expected = audit_overlay(before, Tree(data))
                    report_errors(hazards, f'{label} audit')
                    strict_failure |= bool(hazards)
                    out = directory / f'{label}-{index}.dtb'
                    print(f'Apply overlay {index} using {label}', flush=True)
                    if label == 'libfdt':
                        subprocess.run([command, '-i', current, '-o', out, part], check=True)
                    else:
                        subprocess.run([command, current, part, out], check=True)
                    after = read_tree(out)
                    faults = check_merged_fixups(after, expected)
                    if label == 'libufdt':
                        faults.extend(
                            f'base phandle changed at {path}: {handle:#x} -> '
                            f'{after.path_handles.get(path)}'
                            for path, handle in before.path_handles.items()
                            if after.path_handles.get(path) != handle
                        )
                    report_errors(faults, f'{label} audit')
                    strict_failure |= bool(faults)
                    current = out
                results[label] = current
                if args.strict or args.ufdt:
                    _, errors = normalize(read_tree(current))
                    report_errors(errors, label)
                    strict_failure |= bool(errors)
                print(f'{label} merged FDT: {current.stat().st_size} bytes')
            if args.ufdt:
                strict_failure |= report_comparison(
                    compare(read_tree(results['libfdt']), read_tree(results['libufdt'])),
                    args.report,
                )
            for key, output in [('libfdt', args.merged), ('libufdt', args.ufdt_merged)]:
                if output:
                    shutil.copyfile(results[key], output)
    finally:
        if hashlib.sha256(original).digest() != hashlib.sha256(args.overlay.read_bytes()).digest():
            raise ValueError(f'overlay input changed during validation: {args.overlay}')
    return int(args.strict and strict_failure)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    merge_parser = sub.add_parser('merge', help='audit and apply a raw overlay or Android DT table')
    merge_parser.add_argument('base', type=Path)
    merge_parser.add_argument('overlay', type=Path)
    merge_parser.add_argument('--index', action='append', type=int,
                              help='DT table index, repeated in observed LK order')
    merge_parser.add_argument('--fdtoverlay', default='fdtoverlay')
    merge_parser.add_argument('--ufdt', help='path to Android ufdt_apply_overlay')
    merge_parser.add_argument('--merged', type=Path, help='save the libfdt result')
    merge_parser.add_argument('--ufdt-merged', type=Path, help='save the libufdt result')
    merge_parser.add_argument('--report', type=Path, help='save the engine comparison as JSON')
    merge_parser.add_argument('--strict', action='store_true',
                              help='fail for phandle overwrites, validation errors or engine differences')

    validate_parser = sub.add_parser('validate', help='audit a merged tree')
    validate_parser.add_argument('tree', type=Path)

    compare_parser = sub.add_parser('compare', help='compare two merged FDTs')
    compare_parser.add_argument('reference', type=Path)
    compare_parser.add_argument('candidate', type=Path)
    compare_parser.add_argument('--report', type=Path, help='save the detailed comparison as JSON')

    args = parser.parse_args()
    try:
        if args.command == 'merge':
            return merge(args)
        if args.command == 'compare':
            if args.report and any(args.report.resolve() == p.resolve()
                                   or (args.report.exists() and args.report.samefile(p))
                                   for p in (args.reference, args.candidate)):
                raise ValueError('report aliases an input DT image')
            return int(report_comparison(compare(read_tree(args.reference),
                                                 read_tree(args.candidate)), args.report))
        _, errors = normalize(read_tree(args.tree))
        report_errors(errors, 'validation')
        return int(bool(errors))
    except (OSError, ValueError, EOFError, struct.error, zlib.error, subprocess.CalledProcessError) as exc:
        print(f'{parser.prog}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
