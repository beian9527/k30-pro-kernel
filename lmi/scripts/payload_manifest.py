#!/usr/bin/env python3
"""Bind every packaging input (including installed modules) to build completion."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys


REQUIRED_INPUTS = {'.config', 'System.map', 'include/config/kernel.release',
                   'include/generated/utsrelease.h', 'arch/arm64/boot/vmlinuz.efi',
                   'arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dtb',
                   'modules.order', 'modules.builtin'}

#: Emitted only when built-in code carries module metadata; package-deb.sh
#: applies the same "validate when present" rule.
OPTIONAL_INPUTS = {'modules.builtin.modinfo'}


def validate_modules(root, release, modules=None):
    root = Path(root)
    modules = Path(modules) if modules is not None else root / 'lib/modules' / release
    expected = set()
    for name in (root / 'modules.order').read_text().splitlines():
        if (not name or name.startswith('/') or
                any(part in {'', '.', '..'} for part in name.split('/')) or
                not name.endswith(('.o', '.ko'))):
            raise ValueError('invalid modules.order entry: ' + name)
        name = 'kernel/' + (name[:-2] + '.ko' if name.endswith('.o') else name)
        if name in expected:
            raise ValueError('duplicate modules.order entry: ' + name)
        expected.add(name)
    modular = any(re.fullmatch(r'CONFIG_\w+=m', line)
                  for line in (root / '.config').read_text().splitlines())
    if modular and (not modules.is_dir() or not expected):
        raise ValueError('modular kernel requires installed modules and non-empty modules.order')
    if not modular and expected:
        raise ValueError('non-modular configuration has a non-empty modules.order')
    found = set()
    for path in modules.rglob('*'):
        if not re.search(r'\.ko(?:\.(?:gz|xz|zst))?$', path.name):
            continue
        name = re.sub(r'\.(?:gz|xz|zst)$', '', path.relative_to(modules).as_posix())
        if name not in expected:
            raise ValueError('unexpected installed module: ' + str(path))
        if (name in found or path.is_symlink() or not path.is_file() or
                not path.stat().st_size or
                any(parent.is_symlink() for parent in path.parents if parent != modules.parent)):
            raise ValueError('invalid or duplicate installed module: ' + str(path))
        found.add(name)
    if expected - found:
        raise ValueError('missing installed module: ' + ', '.join(sorted(expected - found)))


def snapshot(root, release):
    root = Path(root)
    validate_modules(root, release)
    names = set(REQUIRED_INPUTS)
    names.update(name for name in OPTIONAL_INPUTS if (root / name).exists())
    # cp dereferences core inputs. Reject symlink leaves and ancestor paths,
    # rather than recording a link whose external target could change unseen.
    for name in names:
        path = root / name
        if any((root / parent).is_symlink() for parent in [Path(name), *Path(name).parents] if str(parent) != '.'):
            raise ValueError('symlink in core payload input: ' + name)
    modules = root / 'lib/modules' / release
    if modules.exists():
        for path in modules.rglob('*'):
            relative = path.relative_to(modules)
            if relative.parts[0] in {'build', 'source'}:
                continue
            if not path.is_dir() or path.is_symlink():
                names.add(path.relative_to(root).as_posix())
    result = {}
    for name in sorted(names):
        path = root / name
        if path.is_symlink():
            result[name] = {'symlink': os.readlink(path)}
        elif path.is_file():
            result[name] = {'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        else:
            raise ValueError('missing payload manifest input: ' + name)
    return (json.dumps(result, sort_keys=True, separators=(',', ':')) + '\n').encode()


def main():
    mode, directory, release, *extra = sys.argv[1:]
    root = Path(directory)
    if mode == 'validate-modules':
        validate_modules(root, release, *extra)
        return
    manifest = root / '.payload-manifest.json'
    data = snapshot(root, release)
    if mode == 'write':
        manifest.write_bytes(data)
    elif mode == 'verify':
        stamp = dict(line.split('=', 1) for line in (root / '.build-complete').read_text().splitlines()
                     if '=' in line and not line.startswith('#'))
        recorded = manifest.read_bytes()
        if hashlib.sha256(recorded).hexdigest() != stamp.get('payload_manifest_sha256'):
            raise ValueError('payload manifest is not bound to the build completion stamp')
        if recorded != data:
            raise ValueError('payload manifest mismatch: build payload changed')
    else:
        raise ValueError('unknown manifest operation')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit('FATAL: ' + str(error))
