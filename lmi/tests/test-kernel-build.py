#!/usr/bin/env python3
"""Exercise build/package gates with isolated Git trees and a small Kbuild shim.

The real scripts, fragment merger, assertions, manifest and dpkg-deb run here;
only compilation is substituted. Real Kconfig checks run separately.
"""

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tarfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
MAKE_SHIM = r'''#!/usr/bin/env python3
import os
from pathlib import Path
import re
import sys

args = sys.argv[1:]
if 'kernelversion' in args:
    print('7.3.3')
    sys.exit(0)
out = Path(next(a[2:] for a in args if a.startswith('O=')))
if 'defconfig' in args:
    (out / '.config').write_text('CONFIG_LOCALVERSION=""\nCONFIG_EXTRA_FIRMWARE=""\n')
    if os.environ.get('LMI_TEST_CONFIG_FAIL') == 'defconfig':
        sys.exit(74)
elif 'olddefconfig' in args:
    if os.environ.get('LMI_TEST_CONFIG_FAIL') == 'olddefconfig':
        sys.exit(75)
else:
    suffix = re.search(r'^CONFIG_LOCALVERSION="(.*)"$',
                       (out / '.config').read_text(), re.M)[1]
    release = '7.3.3' + suffix
    modular = '=m\n' in (out / '.config').read_text()
    if 'modules_install' in args:
        stage = Path(next(a.split('=', 1)[1] for a in args if a.startswith('INSTALL_MOD_PATH=')))
        module = stage / 'lib/modules' / release / 'kernel/drivers/fixture.ko'
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_bytes(b'current fixture module')
        sys.exit(1 if os.environ.get('LMI_TEST_INSTALL_FAIL') else 0)
    payloads = {
        'include/config/kernel.release': release + '\n',
        'include/generated/utsrelease.h': '#define UTS_RELEASE "' + release + '"\n',
        'arch/arm64/boot/vmlinuz.efi': Path('source.txt').read_text() +
            '\nbuild_version=' + os.environ.get('KBUILD_BUILD_VERSION', '<unset>'),
        'arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dtb': 'fixture DTB\n',
        'System.map': 'fixture symbols\n',
        'modules.order': 'drivers/fixture.o\n' if modular else '',
        'modules.builtin': '',
    }
    for name, data in payloads.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
'''


class KernelBuildTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory(prefix='lmi-build-test-')
        self.addCleanup(self.workspace.cleanup)
        self.base = Path(self.workspace.name)
        # Spaces in both directories also exercise the merger's input handling.
        self.repo = self.base / 'kernel tree'
        self.out = self.base / 'build output'
        self.ledger = self.base / 'kernel-abi.ledger'
        self.scripts = self.repo / 'lmi/scripts'
        self.scripts.mkdir(parents=True)
        for name in ('build-kernel.sh', 'package-deb.sh', 'source-state.sh',
                     'kernel_ledger.py', 'payload_manifest.py', 'assert-fragments.py'):
            shutil.copyfile(ROOT / 'lmi/scripts' / name, self.scripts / name)
        merger = self.repo / 'scripts/kconfig/merge_config.sh'
        merger.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / 'scripts/kconfig/merge_config.sh', merger)
        server = '\n'.join('CONFIG_' + key + '=y' for key in (
            'ZRAM', 'ZRAM_BACKEND_ZSTD', 'NF_TABLES', 'IPV6', 'BRIDGE', 'VETH',
            'OVERLAY_FS', 'BLK_DEV_INITRD', 'CMDLINE_FROM_BOOTLOADER')) + '\n'
        (self.scripts / 'sm8250-server.config').write_text(server)
        (self.scripts / 'sm8250-xiaomi-lmi.config').write_text(
            '# CONFIG_CMDLINE_FORCE is not set\n')
        symbols = ('ZRAM', 'ZRAM_BACKEND_ZSTD', 'NF_TABLES', 'IPV6', 'BRIDGE',
                   'VETH', 'OVERLAY_FS', 'BLK_DEV_INITRD', 'CMDLINE_FROM_BOOTLOADER',
                   'CMDLINE_FORCE', 'LOCALVERSION', 'EXTRA_FIRMWARE',
                   'EXTRA_FIRMWARE_DIR', 'FIXTURE')
        (self.repo / 'Kconfig').write_text(''.join('config ' + key + '\n\tbool\n'
                                                  for key in symbols) +
                                         'config HELP_EXAMPLE\n\tbool\n\thelp\n'
                                         '\t  config select\n\t  config if\n')
        (self.repo / 'source.txt').write_text('registered source\n')
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'make').write_text(MAKE_SHIM)
        (bin_dir / 'make').chmod(0o755)
        (bin_dir / 'depmod').write_text('#!/bin/sh\nexit 0\n')
        (bin_dir / 'depmod').chmod(0o755)
        self.env = os.environ.copy()
        for key in ('KBUILD_BUILD_VERSION', 'LEDGER_FILE', 'SOURCE_DATE_EPOCH',
                    'KCONFIG_CONFIG'):
            self.env.pop(key, None)
        self.env['PATH'] = str(bin_dir) + os.pathsep + self.env['PATH']
        self.git('init', '-q')
        self.git('add', '.')
        self.git('-c', 'user.name=Build Test', '-c', 'user.email=test@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
        self.commit = self.git('rev-parse', 'HEAD').stdout.strip()
        self.ok(self.build('--force-ledger-bypass', '--abi', '69', '--dry-run'))
        self.register_config()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], env=self.env,
                              text=True, capture_output=True, check=True, timeout=15)

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def run_script(self, name, *args, env=None):
        return subprocess.run(['bash', str(self.scripts / name), '-O', str(self.out),
                               '--ledger', str(self.ledger), *args], env=env or self.env,
                              text=True, capture_output=True, timeout=30)

    def build(self, *args, **kwargs):
        return self.run_script('build-kernel.sh', *args, **kwargs)

    def package(self, *args):
        return self.run_script('package-deb.sh', *args)

    def test_conflicts_tool_error_is_fatal(self):
        self.ok(self.build())
        paste = self.base / 'bin/paste'
        paste.write_text('#!/bin/sh\ncat >/dev/null\nexit 73\n')
        paste.chmod(0o755)
        result = self.package()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(list(self.out.glob('*.deb')))

    def test_completion_hash_failure_never_publishes_stamp(self):
        real_python = shutil.which('python3')
        wrapper = self.base / 'bin/python3'
        wrapper.write_text('#!' + real_python + '\n' +
                           'import os, sys\nfrom pathlib import Path\n'
                           f'out = Path({str(self.out)!r})\n'
                           'if "hash-config" in sys.argv and (out / ".payload-manifest.json").exists():\n'
                           '    sys.exit(42)\n'
                           f'os.execv({real_python!r}, [{real_python!r}, *sys.argv[1:]])\n')
        wrapper.chmod(0o755)
        result = self.build()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.out / '.build-complete').exists())
        self.assertFalse(list(self.out.glob('.build-complete.*')))

    def test_unknown_fragment_values_and_help_pseudo_symbols(self):
        fragment = self.base / 'unknown.config'
        for symbol in ('UNKNOWN', 'select', 'if'):
            for value in ('n', 'y', 'm'):
                with self.subTest(symbol=symbol, value=value):
                    fragment.write_text(f'CONFIG_{symbol}={value}\n')
                    self.assert_rejected(self.build('--dry-run', '-c', str(fragment)),
                                         'no Kconfig entry declares')

    def test_legacy_drift_cannot_waive_security_changes(self):
        config = self.base / 'legacy.config'
        config.write_text('CONFIG_SECURITY=y\nCONFIG_CC_VERSION_TEXT="gcc old"\n')
        digest = subprocess.run(
            ['python3', str(self.scripts / 'kernel_ledger.py'), 'hash-config',
             str(config), '--abi', '37', '--raw'], check=True, capture_output=True, text=True,
            timeout=5).stdout.strip()
        ledger = self.base / 'legacy.ledger'
        ledger.write_text(f'37 | 7.3.3-lmi37 | {self.commit} | {digest} | '
                          '2026-11-14 | current | legacy fixture\n')
        config.write_text('CONFIG_SECURITY=n\nCONFIG_CC_VERSION_TEXT="gcc old"\n')
        result = subprocess.run(
            ['python3', str(self.scripts / 'kernel_ledger.py'), 'verify-config',
             '--ledger', str(ledger), '--config', str(config), '--allow-legacy-drift'],
            capture_output=True, text=True, timeout=5)
        self.assert_rejected(result, 'Unregistered kernel configuration')

    def test_package_modes_and_bytes_ignore_callers_umask(self):
        self.ok(self.build())
        snapshots = []
        for mask in (0o022, 0o002, 0o077):
            previous = os.umask(mask)
            try:
                self.ok(self.package())
            finally:
                os.umask(previous)
            deb = next(self.out.glob('*.deb'))
            snapshots.append(deb.read_bytes())
            control = subprocess.run(['dpkg-deb', '--ctrl-tarfile', str(deb)],
                                     capture_output=True, check=True, timeout=15)
            # Inspect the package itself: an extracting filesystem may impose
            # inherited ACLs or mount modes on newly created files.
            with tarfile.open(fileobj=io.BytesIO(control.stdout)) as archive:
                self.assertEqual(archive.getmember('./control').mode, 0o644)
                for name in ('prerm', 'postinst', 'postrm'):
                    self.assertEqual(archive.getmember('./' + name).mode, 0o755)
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[0], snapshots[2])

    def register_config(self):
        config = self.out / '.config'
        hash69 = subprocess.run(
            ['python3', str(self.scripts / 'kernel_ledger.py'), 'hash-config',
             str(config), '--abi', '69'], text=True, capture_output=True,
            check=True, timeout=5).stdout.strip()
        # This fixture has no toolchain keys, so ABI 68 uses the same policy.
        historical = self.base / 'historical.config'
        historical.write_text(config.read_text().replace('-69-stable-lmi', '-68-stable-lmi'))
        hash68 = subprocess.run(
            ['python3', str(self.scripts / 'kernel_ledger.py'), 'hash-config',
             str(historical), '--abi', '68'], text=True, capture_output=True,
            check=True, timeout=5).stdout.strip()
        self.ledger.write_text(
            f'68 | 7.3.3-68-stable-lmi | {self.commit[:12]} | {hash68} | '
            '2026-11-14 | superseded | historical fixture\n'
            f'69 | 7.3.3-69-stable-lmi | {self.commit} | {hash69} | '
            '2026-11-14 | current | fixture\n')

    def stamp(self):
        return dict(line.split('=', 1) for line in
                    (self.out / '.build-complete').read_text().splitlines()
                    if '=' in line and not line.startswith('#'))

    def assert_rejected(self, result, message):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)

    def test_verified_build_package_and_build_version(self):
        self.ok(self.build())
        self.assertEqual(self.stamp()['verified'], '1')
        image = self.out / 'arch/arm64/boot/vmlinuz.efi'
        first = image.read_bytes()
        self.assertIn(b'build_version=1', first)
        self.ok(self.build())
        self.assertEqual(first, image.read_bytes())
        self.ok(self.build('--check-ledger'))
        self.ok(self.package())
        first_deb = next(self.out.glob('*.deb')).read_bytes()
        self.ok(self.package())
        self.assertEqual(first_deb, next(self.out.glob('*.deb')).read_bytes())
        env = dict(self.env, KBUILD_BUILD_VERSION='7')
        self.ok(self.build(env=env))
        self.assertIn(b'build_version=7', image.read_bytes())

    def test_dry_run_preserves_completed_output(self):
        self.ok(self.build())
        protected = ('.config', '.build-complete', '.payload-manifest.json')
        before = {name: (self.out / name).read_bytes() for name in protected}
        fragment = self.base / 'dry-run.config'
        fragment.write_text('CONFIG_FIXTURE=y\n')
        for stage, status in (('', 0), ('defconfig', 74), ('olddefconfig', 75)):
            with self.subTest(stage=stage):
                result = self.build('--dry-run', '--force-ledger-bypass',
                                    '-c', str(fragment),
                                    env=dict(self.env, LMI_TEST_CONFIG_FAIL=stage))
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                for name, content in before.items():
                    self.assertEqual((self.out / name).read_bytes(), content, name)
                self.ok(self.package())

    def test_real_build_invalidates_stamp_before_config_generation(self):
        for stage, status in (('defconfig', 74), ('olddefconfig', 75)):
            with self.subTest(stage=stage):
                self.ok(self.build())
                result = self.build(env=dict(self.env, LMI_TEST_CONFIG_FAIL=stage))
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertFalse((self.out / '.build-complete').exists())
                self.assert_rejected(self.package(), '.build-complete')

    def test_debug_build_cannot_become_verified_by_restoring_source(self):
        self.ok(self.build('--force-ledger-bypass'))
        self.assertEqual(self.stamp()['verified'], '0')
        source = self.repo / 'source.txt'
        original = source.read_text()
        source.write_text('unregistered debug source\n')
        self.ok(self.build('--force-ledger-bypass'))
        source.write_text(original)
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.assertEqual(self.stamp()['verified'], '0')
        self.assert_rejected(self.package(), 'stamp is unverified')
        self.assert_rejected(self.build('--check-ledger'), 'stamp is unverified')
        self.ok(self.package('--force-ledger-bypass'))

    def test_debug_package_preserves_formal_package_at_same_abi(self):
        self.ok(self.build())
        self.ok(self.package())
        formal = next(self.out.glob('*.deb'))
        digest = hashlib.sha256(formal.read_bytes()).digest()
        (self.repo / 'source.txt').write_text('unregistered debug source\n')
        self.ok(self.build('--force-ledger-bypass'))
        self.ok(self.package('--force-ledger-bypass'))
        self.assertEqual(hashlib.sha256(formal.read_bytes()).digest(), digest)
        self.assertEqual(list(self.out.glob('*.deb')), [formal])
        debug, = (self.out / 'debug').glob('*.deb')
        metadata = subprocess.run(['dpkg-deb', '-f', str(debug), 'Package',
                                   'Version', 'Conflicts', 'Description'],
                                  check=True, capture_output=True, text=True,
                                  timeout=10).stdout
        self.assertIn('Package: linux-image-7.3.3-69-stable-lmi-debug\n', metadata)
        self.assertIn('Version: 7.3.3-69-stable-lmi-1~debug\n', metadata)
        self.assertIn('linux-image-7.3.3-69-stable-lmi\n', metadata)
        self.assertIn('Unverified debug', metadata)

    def replace_ledger_after(self, tool, stage, replacement):
        executable = shutil.which(tool)
        wrapper = self.base / 'bin' / tool
        wrapper.write_text(
            f'#!{shutil.which("python3")}\nimport subprocess, sys\nfrom pathlib import Path\n'
            f'result = subprocess.call([{executable!r}, *sys.argv[1:]])\n'
            f'if result == 0 and {stage!r} in sys.argv:\n'
            f'    pending = Path({str(self.base / "ledger.pending")!r})\n'
            f'    pending.write_text({replacement!r})\n'
            f'    pending.replace({str(self.ledger)!r})\n'
            'sys.exit(result)\n')
        wrapper.chmod(0o755)

    def test_explicit_abi_uses_one_ledger_snapshot(self):
        original = self.ledger.read_text()
        changed = original.replace(' | current |', ' | superseded |')
        replacement = changed + (f'70 | 7.3.3-70-stable-lmi | {self.commit} | '
                                 f'{"0" * 64} | 2026-11-15 | current | replacement\n')
        digest = original.splitlines()[-1].split('|')[3].strip()
        replacement = replacement.replace(digest, 'f' * 64)
        self.replace_ledger_after('python3', 'show', replacement)
        self.ok(self.build('--abi', '69'))
        self.assertEqual(self.stamp()['config_sha256'], digest)
        self.assertEqual(self.ledger.read_text(), replacement)
        self.ledger.write_text(original)
        self.ok(self.package('--abi', '69'))
        self.assertEqual(self.ledger.read_text(), replacement)
        deb, = self.out.glob('*.deb')
        conflicts = subprocess.run(['dpkg-deb', '-f', str(deb), 'Conflicts'],
                                   check=True, capture_output=True, text=True,
                                   timeout=10).stdout.strip()
        self.assertEqual(conflicts, 'linux-image-7.3.3-68-stable-lmi')

    def test_current_abi_rechecks_ledger_at_publication(self):
        original = self.ledger.read_text()
        changed = original.replace(' | current | fixture', ' | current | revised fixture')
        self.replace_ledger_after('python3', 'write', changed)
        self.assert_rejected(self.build(), 'kernel ABI ledger changed')
        self.assertFalse((self.out / '.build-complete').exists())
        (self.base / 'bin/python3').unlink()
        self.ledger.write_text(original)
        self.ok(self.build())
        self.replace_ledger_after('dpkg-deb', '--build', changed)
        self.assert_rejected(self.package(), 'kernel ABI ledger changed')
        self.assertFalse(list(self.out.glob('*.deb')))

    def test_legacy_and_invalid_verification_states_are_rejected(self):
        self.ok(self.build())
        stamp = self.out / '.build-complete'
        original = stamp.read_text()
        for field in ('', 'verified=0\n', 'verified=2\n', 'verified=1\nverified=0\n'):
            with self.subTest(field=field):
                stamp.write_text(original.replace('verified=1\n', field))
                self.assert_rejected(self.package(), 'stamp is unverified')
                self.assert_rejected(self.build('--check-ledger'), 'stamp is unverified')

    def test_historical_abbreviated_commit(self):
        self.ok(self.build('--abi', '68'))
        self.ok(self.build('--abi', '68', '--check-ledger'))
        self.ok(self.package('--abi', '68'))
        self.assertEqual(self.stamp()['kernelrelease'], '7.3.3-68-stable-lmi')

    def test_unresolved_and_noncommit_ledger_objects(self):
        self.ok(self.build())
        original = self.ledger.read_text()
        blob = self.git('rev-parse', 'HEAD:source.txt').stdout.strip()
        for revision in ('f' * 40, blob):
            with self.subTest(revision=revision):
                self.ledger.write_text(original.replace(self.commit + ' |', revision + ' |'))
                self.assert_rejected(self.build('--check-ledger'), 'unique commit')
                self.assert_rejected(self.package(), 'unique commit')

    def test_check_ledger_requires_completion_and_unchanged_payload(self):
        self.ok(self.build())
        stamp = self.out / '.build-complete'
        original = stamp.read_bytes()
        stamp.unlink()
        self.assert_rejected(self.build('--check-ledger'), '.build-complete')
        self.assert_rejected(self.build('--check-ledger', '--force-ledger-bypass'), '.build-complete')
        stamp.write_bytes(original)
        image = self.out / 'arch/arm64/boot/vmlinuz.efi'
        original_image = image.read_bytes()
        image.unlink()
        self.assert_rejected(self.build('--check-ledger'), 'missing payload manifest input')
        self.assert_rejected(self.build('--check-ledger', '--force-ledger-bypass'),
                             'missing payload manifest input')
        image.write_bytes(original_image + b'tampered')
        self.assert_rejected(self.build('--check-ledger'), 'payload manifest mismatch')
        self.assert_rejected(self.package(), 'payload manifest mismatch')

        # A debug stamp mismatch must not hide a missing payload in check mode.
        stamp.write_text(original.decode().replace('config_sha256=', 'unused_config_sha256='))
        self.assert_rejected(self.build('--check-ledger', '--force-ledger-bypass'),
                             'stale or mixed build artifacts')

    def test_check_ledger_obeys_output_lock(self):
        self.ok(self.build())
        with (self.out / '.build.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_rejected(self.build('--check-ledger'), 'already using')
            self.assert_rejected(self.package(), 'already using')

    def test_fragment_and_firmware_paths(self):
        fragment = self.base / '自定义 fragment.config'
        fragment.write_text('CONFIG_EXTRA_FIRMWARE="fixture.bin"\n')
        firmware = self.base / '固件目录'
        firmware.mkdir()
        (firmware / 'fixture.bin').write_bytes(b'fixture firmware')
        self.ok(self.build('--force-ledger-bypass', '--dry-run',
                           '-c', str(fragment), '-f', str(firmware)))
        self.assertIn('CONFIG_EXTRA_FIRMWARE_DIR=' + json.dumps(str(firmware), ensure_ascii=False),
                      (self.out / '.config').read_text())
        self.assertFalse(list(self.out.glob('.lmi-merge.*')))

    def test_module_install_replaces_stale_tree_and_rejects_extras(self):
        fragment = self.base / 'modules.config'
        fragment.write_text('CONFIG_FIXTURE=m\n')
        args = ('-c', str(fragment))
        self.ok(self.build('--force-ledger-bypass', '--dry-run', *args))
        self.register_config()
        modules = self.out / 'lib/modules/7.3.3-69-stable-lmi'
        for location in ('kernel', 'updates', 'extra'):
            path = modules / location / 'stale.ko'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'stale')
        self.ok(self.build(*args))
        self.assertEqual([p.relative_to(modules).as_posix() for p in modules.rglob('*.ko')],
                         ['kernel/drivers/fixture.ko'])
        self.ok(self.package())
        # Even re-snapshotting or bypass packaging must reject foreign modules.
        for location in ('kernel', 'updates', 'extra'):
            for suffix in ('', '.gz', '.xz', '.zst'):
                with self.subTest(location=location, suffix=suffix):
                    extra = modules / location / ('stale.ko' + suffix)
                    extra.parent.mkdir(parents=True, exist_ok=True)
                    extra.write_bytes(b'stale')
                    result = subprocess.run(
                        ['python3', str(self.scripts / 'payload_manifest.py'),
                         'write', str(self.out), '7.3.3-69-stable-lmi'],
                        capture_output=True, text=True, timeout=5)
                    self.assert_rejected(result, 'unexpected installed module')
                    self.assert_rejected(self.package('--force-ledger-bypass'),
                                         'unexpected installed module')
                    extra.unlink()
        # A failed install must not publish partial modules or a completion stamp.
        original = (modules / 'kernel/drivers/fixture.ko').read_bytes()
        result = self.build(*args, env=dict(self.env, LMI_TEST_INSTALL_FAIL='1'))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((modules / 'kernel/drivers/fixture.ko').read_bytes(), original)
        self.assertFalse((self.out / '.build-complete').exists())
        self.assertFalse(list(self.out.glob('.lmi-modules.*')))
        # An all-builtin rebuild must remove the entire previous module tree too.
        self.ok(self.build('--force-ledger-bypass', '--dry-run'))
        self.register_config()
        self.ok(self.build())
        self.assertEqual(list(modules.rglob('*.ko')), [])
        self.ok(self.package())

    def test_firmware_control_characters_are_rejected(self):
        for character in ('\n', '\r', '\t', '\x7f'):
            with self.subTest(character=repr(character)):
                firmware = self.base / ('firmware' + character)
                firmware.mkdir()
                self.assert_rejected(
                    self.build('--force-ledger-bypass', '--dry-run', '-f', str(firmware)),
                    'unsupported control characters')
                alias = self.base / ('firmware-link-' + str(ord(character)))
                alias.symlink_to(firmware)
                self.assert_rejected(
                    self.build('--force-ledger-bypass', '--dry-run', '-f', str(alias)),
                    'unsupported control characters')

    def test_firmware_kconfig_escapes_and_kbuild_path_limits(self):
        fragment = self.base / 'firmware.config'
        for name in ('中文固件', 'with space', 'with"quote', 'with\\backslash'):
            with self.subTest(name=name):
                directory = self.base / name
                directory.mkdir()
                (directory / 'fixture.bin').write_bytes(b'firmware')
                fragment.write_text('CONFIG_EXTRA_FIRMWARE="fixture.bin"\n'
                                    'CONFIG_EXTRA_FIRMWARE_DIR=' +
                                    json.dumps(str(directory), ensure_ascii=False) + '\n')
                # Check both -f's encoder and strings already in fragments.
                for override in ((), ('-f', str(directory))):
                    result = self.build('--force-ledger-bypass', '--dry-run',
                                        '-c', str(fragment), *override)
                    if name == '中文固件':
                        self.ok(result)
                    else:
                        self.assert_rejected(result, 'unsupported by Kbuild firmware Makefile')
                        self.assertIn(repr(str(directory)), result.stderr)
                        self.assertNotIn('EXTRA_FIRMWARE_DIR does not exist', result.stderr)

    def test_disabled_symbols_in_scripts_and_fixture_exclusion(self):
        plugins = self.repo / 'scripts/gcc-plugins/Kconfig'
        plugins.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / 'scripts/gcc-plugins/Kconfig', plugins)
        fixture = self.repo / 'scripts/kconfig/tests/bogus/Kconfig'
        fixture.parent.mkdir(parents=True)
        fixture.write_text('config FIXTURE_ONLY\n\tbool\n')
        config = self.base / 'absent.config'
        config.write_text('CONFIG_LOCALVERSION="-69-stable-lmi"\n')
        fragment = self.base / 'disabled.config'
        command = ['python3', str(self.scripts / 'assert-fragments.py'),
                   str(config), str(fragment), '--localversion=-69-stable-lmi',
                   '--kconfig-root=' + str(self.repo)]
        fragment.write_text('CONFIG_GCC_PLUGINS=n\nCONFIG_GCC_PLUGIN_LATENT_ENTROPY=n\n')
        self.ok(subprocess.run(command, text=True, capture_output=True, timeout=5))
        for name in ('GCC_PLUGIN_LATENT_ENTROPYY', 'FIXTURE_ONLY'):
            fragment.write_text('CONFIG_' + name + '=n\n')
            self.assert_rejected(subprocess.run(command, text=True, capture_output=True,
                                                timeout=5), 'no Kconfig entry declares')

    def test_maintainer_hook_actions_and_environment(self):
        for initrd in ('Yes', 'No'):
            with self.subTest(initrd=initrd):
                args = []
                if initrd == 'No':
                    self.out = self.base / 'build without initrd'
                    fragment = self.base / 'no-initrd.config'
                    fragment.write_text('# CONFIG_BLK_DEV_INITRD is not set\n')
                    args = ['-c', str(fragment)]
                    self.ok(self.build('--force-ledger-bypass', '--dry-run', *args))
                    self.register_config()
                self.ok(self.build(*args))
                self.ok(self.package())
                control = self.base / ('control-' + initrd)
                subprocess.run(['dpkg-deb', '--control', str(next(self.out.glob('*.deb'))),
                                str(control)], check=True, capture_output=True, timeout=10)
                hooks = self.base / ('hooks-' + initrd)
                log = self.base / ('hook-log-' + initrd)
                env = dict(self.env, HOOK_LOG=str(log))
                for script, action, ignored in (
                    ('postinst', 'configure', ('abort-upgrade', 'abort-remove', 'abort-deconfigure')),
                    ('postrm', 'remove', ('upgrade', 'failed-upgrade', 'abort-install', 'disappear')),
                ):
                    hookdir = hooks / (script + '.d')
                    hookdir.mkdir(parents=True)
                    recorder = hookdir / '10-record'
                    recorder.write_text(
                        '#!/usr/bin/env python3\nimport json, os, sys\n'
                        'with open(os.environ["HOOK_LOG"], "a") as stream:\n'
                        '    stream.write(json.dumps([os.environ["DEB_MAINT_PARAMS"], '
                        'os.environ["INITRD"], os.environ["KERNELRELEASE"], sys.argv[1:]]) + "\\n")\n')
                    recorder.chmod(0o755)
                    maint = control / script
                    subprocess.run(['sh', '-n', str(maint)], check=True, timeout=5)
                    # Redirect hook paths only; no installed /boot or host hook is executed.
                    maint.write_text(maint.read_text().replace('/etc/kernel', str(hooks)))
                    before = log.read_text().splitlines() if log.exists() else []
                    for skipped in ignored:
                        subprocess.run(['sh', str(maint), skipped, 'old-version'], env=env,
                                       check=True, capture_output=True, timeout=5)
                    self.assertEqual(log.read_text().splitlines() if log.exists() else [], before)
                    subprocess.run(['sh', str(maint), action, 'old-version'], env=env,
                                   check=True, capture_output=True, timeout=5)
                    lines = log.read_text().splitlines()
                    self.assertEqual(len(lines), len(before) + 1)
                    self.assertEqual(json.loads(lines[-1]), [
                        action + ' old-version', initrd, '7.3.3-69-stable-lmi',
                        ['7.3.3-69-stable-lmi', '/boot/vmlinuz-7.3.3-69-stable-lmi']])


if __name__ == '__main__':
    unittest.main(verbosity=2)
