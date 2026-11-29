#!/usr/bin/env python3
"""Strict MT6895 feature rebuilds over a prepared kernel/vendor baseline.

--plan only reads and prints JSON; it never invokes Kbuild or creates a lock,
output directory, symbol table, or metadata file. See FEATURES.md.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

WS = Path(__file__).resolve().parents[1]
DM = WS / 'vendor/device_modules'
KERNEL = WS / 'kernel'
OUT = WS / 'out'
MANIFEST = WS / 'scripts/xaga-feature-builds.json'
LOCK = Path('/tmp/xaga-vendor-build.lock')


def fail(message):
    raise ValueError(message)


def under_tree(value):
    path = (WS / value).resolve()
    if Path(value).is_absolute() or not path.is_relative_to(WS):
        fail('Expected path relative to kernel-src: ' + value)
    return path


def file_info(path):
    if not path.is_file():
        fail('Missing prepared-baseline input: ' + str(path))
    data = path.read_bytes()
    return {'path': str(path), 'bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest()}


def rows(path):
    result = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) not in (4, 5) or not re.fullmatch(r'0x[0-9a-fA-F]+', fields[0]):
            fail(f'Malformed symvers: {path}:{number}')
        result.append(fields)
    return result


def manifest():
    data = json.loads(MANIFEST.read_text())
    if data['schema_version'] != 1 or data['platform'] != 'mt6895':
        fail('Only the verified MT6895 recipe schema is supported')
    seen, modules = set(), set()
    for recipe in data['recipes']:
        name = recipe['id']
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', name) or name in seen:
            fail('Invalid or duplicate recipe id: ' + name)
        seen.add(name)
        target = under_tree(recipe['module'])
        if not target.is_relative_to(WS / 'vendor') or not target.is_dir():
            fail('Missing vendor target: ' + str(target))
        if recipe['module'] in modules:
            fail('Duplicate target: ' + recipe['module'])
        modules.add(recipe['module'])
        if not any((target / n).is_file() for n in ('Kbuild', 'Makefile')):
            fail('Target has no Kbuild/Makefile: ' + str(target))
        if len(recipe['symbol_files']) != len(set(recipe['symbol_files'])):
            fail('Duplicate input table in recipe: ' + name)
        for value in recipe['symbol_files']:
            under_tree(value)
    return data


def baseline_inputs(args, data):
    if not args.baseline:
        fail('--baseline DIR (or FEATURE_BASELINE) is required; first build the matching kernel/vendor baseline')
    base = Path(args.baseline).resolve()
    published, infos = set(), []
    for value in data['baseline_module_lists']:
        path = base / value
        infos.append(file_info(path))
        for line in path.read_text().splitlines():
            name = line.split('#', 1)[0].strip()
            if name:
                if not re.fullmatch(r'[A-Za-z0-9_./+-]+', name):
                    fail('Invalid module name in ' + str(path) + ': ' + name)
                published.add(Path(name).name.removesuffix('.ko').replace('-', '_'))
    if not published:
        fail('Baseline modules.load lists are empty')
    return published, infos


def env_for_build():
    env = os.environ.copy()
    for key in ('MAKEFLAGS', 'MFLAGS', 'KBUILD_OUTPUT', 'KBUILD_SRC', 'KBUILD_EXTMOD',
                'KBUILD_EXTRA_SYMBOLS', 'KBUILD_MODPOST_WARN', 'KCONFIG_CONFIG',
                'KCONFIG_ALLCONFIG', 'KCFLAGS'):
        env.pop(key, None)
    env.update(ARCH='arm64', LLVM='1', LLVM_IAS='1', MTK_PLATFORM='mt6895',
               KCONFIG_EXT_PREFIX=str(DM) + '/',
               DEVICE_MODULES_REL_DIR='../vendor/device_modules',
               DEVICE_MODULES_PATH='$(srctree)/../vendor/device_modules',
               DEVCIE_MODULES_INCLUDE='-I$(srctree)/../vendor/device_modules/include',
               KERNEL_SRC=str(KERNEL))
    env['PATH'] = '/usr/bin:' + env.get('PATH', '')
    return env


def prepare(args, data, recipe, published, baseline):
    target = under_tree(recipe['module'])
    config = file_info(OUT / '.config')
    config_lines = (OUT / '.config').read_text().splitlines()
    if 'CONFIG_MODULES=y' not in config_lines or 'CONFIG_ARM64=y' not in config_lines:
        fail('Prepared configuration must enable ARM64 and MODULES')
    required = [OUT / 'include/config/auto.conf', OUT / 'include/generated/autoconf.h',
                KERNEL / 'Makefile']
    prepared = [file_info(p) for p in required]
    if not (OUT / 'vendor-inc').is_dir():
        fail('Missing prepared out/vendor-inc; this entry does not regenerate headers')
    core = file_info(OUT / 'Module.symvers')
    kernel_names = {line[1] for line in rows(OUT / 'Module.symvers')}
    if not kernel_names:
        fail('Core Module.symvers is empty; build the baseline kernel first')
    inputs = [under_tree(p) for p in recipe['symbol_files']]
    input_info = [file_info(p) for p in inputs]
    aggregate = DM / 'Module.symvers'
    unused_mmp = 'dummy' if 'CONFIG_MTK_MMPROFILE_SUPPORT=y' in config_lines else 'src'
    symbols, origins, overrides, excluded = {}, {}, [], {}
    def exclude(reason):
        excluded[reason] = excluded.get(reason, 0) + 1
    for path, info in zip(inputs, input_info):
        table_rows = rows(path)
        info['export_rows'] = len(table_rows)
        for fields in table_rows:
            name = fields[1]
            owner = Path(fields[2])
            owner = (owner if owner.is_absolute() else OUT / owner).resolve()
            if owner.is_relative_to(target):
                exclude('target_own_exports'); continue
            if name in kernel_names:
                exclude('kernel_exports'); continue
            if '/drivers/misc/mediatek/mmp/' + unused_mmp + '/' in str(owner):
                exclude('inactive_mmp_implementation'); continue
            if path == aggregate and owner.name.replace('-', '_') not in published:
                exclude('not_in_baseline_load_lists'); continue
            if not owner.is_relative_to(WS / 'vendor'):
                fail('Provider owner is outside current vendor tree; rebuild baseline: ' + str(owner))
            ko = owner if owner.suffix == '.ko' else Path(str(owner) + '.ko')
            if not ko.is_file():
                fail('Provider table has no real built KO: ' + str(ko))
            fields[2] = str(owner)
            if name in symbols:
                if symbols[name][2] != fields[2]:
                    fail('Conflicting real providers for ' + name + ': ' + str(symbols[name]) + ' versus ' + str(fields))
                if symbols[name] != fields:
                    overrides.append({'symbol': name, 'previous': origins[name], 'selected': str(path)})
            symbols[name], origins[name] = fields, str(path)
    symtext = ''.join('\t'.join(fields[:4]) + '\t' + (fields[4] if len(fields) == 5 else '') + '\n'
                      for _, fields in sorted(symbols.items()))
    includes = [under_tree('vendor/device_modules/' + p) for p in data['common_include_dirs']]
    for path in includes:
        if not path.is_dir():
            fail('Missing include directory: ' + str(path))
    flags = ' '.join('-I' + str(p) for p in includes) + ' -idirafter ' + str(OUT / 'vendor-inc')
    label = args.label_prefix + '-' + recipe['id']
    logdir = Path(args.log_dir).resolve()
    sym = logdir / (label + '.symvers')
    log = logdir / (label + '.log')
    record = logdir / (label + '.json')
    for path in (sym, log, record):
        if path.exists():
            fail('Refusing to overwrite build evidence: ' + str(path))
    command = ['make', '-C', str(KERNEL), 'O=' + str(OUT),
               'M=' + os.path.relpath(target, KERNEL), 'KERNEL_SRC=' + str(KERNEL),
               'MTK_PLATFORM=mt6895', 'ARCH=arm64', 'LLVM=1', 'LLVM_IAS=1',
               'KCFLAGS=' + flags, 'KBUILD_EXTRA_SYMBOLS=' + str(sym),
               'KBUILD_MODPOST_WARN=', '-j' + str(args.jobs), 'modules']
    meta = {'recipe': recipe, 'label': label, 'plan_only': args.plan,
            'prerequisite': 'already built matching baseline and listed vendor providers',
            'workspace': str(WS), 'command': command,
            'environment': {k: v for k, v in env_for_build().items()
                            if k in ('ARCH', 'LLVM', 'LLVM_IAS', 'MTK_PLATFORM', 'KCONFIG_EXT_PREFIX',
                                     'DEVICE_MODULES_REL_DIR', 'DEVICE_MODULES_PATH', 'DEVCIE_MODULES_INCLUDE', 'KERNEL_SRC', 'PATH')},
            'manifest': file_info(MANIFEST), 'configuration': config, 'kernel_symvers': core,
            'prepared_inputs': prepared, 'baseline_module_lists': baseline,
            'symbol_files': input_info, 'symbol_count': len(symbols),
            'provider_count': len({v[2] for v in symbols.values()}),
            'symvers_sha256': hashlib.sha256(symtext.encode()).hexdigest(),
            'same_owner_overrides': overrides, 'excluded': excluded,
            'outputs': {'symbols': str(sym), 'log': str(log), 'metadata': str(record)}}
    return meta, symtext


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('target', nargs='?', help='Recipe id; use --list to enumerate')
    p.add_argument('--all', action='store_true', help='Rebuild all recipes over existing provider tables, not bootstrap')
    p.add_argument('--list', action='store_true')
    p.add_argument('--plan', action='store_true', help='Validate/read/print only; never invoke Kbuild or write files')
    p.add_argument('--baseline', default=os.environ.get('FEATURE_BASELINE'))
    p.add_argument('--jobs', type=int, default=12)
    p.add_argument('--label-prefix', default=datetime.datetime.now(datetime.timezone.utc).strftime('features-%Y%m%dT%H%M%S%fZ'))
    p.add_argument('--log-dir', default=str(WS / 'logs/features'))
    args = p.parse_args()
    data = manifest()
    if args.list:
        print(json.dumps(data['recipes'], indent=2)); return
    if bool(args.target) == bool(args.all):
        p.error('Specify exactly one recipe id or --all')
    if args.jobs < 1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', args.label_prefix):
        p.error('jobs must be positive and label-prefix must contain only letters/digits/_/-')
    selected = data['recipes'] if args.all else [r for r in data['recipes'] if r['id'] == args.target]
    if not selected:
        p.error('Unknown recipe id: ' + args.target)
    published, baseline = baseline_inputs(args, data)
    if not shutil.which('make', path=env_for_build()['PATH']) or not shutil.which('clang', path=env_for_build()['PATH']):
        fail('Prepared host make/clang toolchain is required')
    if args.plan:
        plans = [prepare(args, data, r, published, baseline)[0] for r in selected]
        print(json.dumps({'plan_only': True, 'recipe_count': len(plans), 'plans': plans}, indent=2))
        return
    with LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Check every required table before the first build; do not bootstrap missing providers.
        for recipe in selected:
            prepare(args, data, recipe, published, baseline)
        for recipe in selected:
            meta, symbols = prepare(args, data, recipe, published, baseline)
            dest = meta['outputs']
            Path(args.log_dir).resolve().mkdir(parents=True, exist_ok=True)
            with open(dest['symbols'], 'x') as stream:
                stream.write(symbols)
            meta['exit_code'] = None
            with open(dest['metadata'], 'x') as stream:
                json.dump(meta, stream, indent=2); stream.write('\n')
            with open(dest['log'], 'x') as stream:
                result = subprocess.run(meta['command'], env=env_for_build(), stdout=stream, stderr=subprocess.STDOUT)
            meta['exit_code'] = result.returncode
            Path(dest['metadata']).write_text(json.dumps(meta, indent=2) + '\n')
            print(json.dumps({'label': meta['label'], 'exit_code': result.returncode, 'metadata': dest['metadata']}), flush=True)
            if result.returncode:
                raise SystemExit(result.returncode)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError) as error:
        print('feature build error: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
