#!/usr/bin/env python3
"""Check ABI selection at the configuration hash CLI boundary."""
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / 'scripts/kernel_ledger.py'


class ConfigHashCliTests(unittest.TestCase):
    def test_explicit_abi_and_historical_policies(self):
        with tempfile.TemporaryDirectory(prefix='lmi-hash-cli-') as name:
            config = Path(name) / '.config'
            payload = ('CONFIG_CC_VERSION_TEXT="fixture"\n'
                       'CONFIG_CC_HAS_FOO=y\n'
                       'CONFIG_GCC_PLUGIN_RANDSTRUCT=y\n'
                       'CONFIG_WIREGUARD=m\n')
            config.write_text(payload)

            def run(*args):
                return subprocess.run(['python3', str(CLI), 'hash-config', str(config), *args],
                                      text=True, capture_output=True, timeout=5)

            missing = run()
            self.assertEqual(missing.returncode, 2)
            self.assertIn('--abi', missing.stderr)
            legacy = run('--abi', '37', '--raw')
            self.assertEqual(legacy.returncode, 0, legacy.stderr)
            self.assertEqual(legacy.stdout.strip(), hashlib.sha256(payload.encode()).hexdigest())
            old = run('--abi', '66')
            current = run('--abi', '69')
            self.assertEqual(old.returncode, 0, old.stderr)
            self.assertEqual(current.returncode, 0, current.stderr)
            self.assertNotEqual(old.stdout, current.stdout)
            config.write_text(payload.replace('CONFIG_CC_HAS_FOO=y', '# CONFIG_CC_HAS_FOO is not set'))
            self.assertEqual(current.stdout, run('--abi', '69').stdout)
            self.assertNotEqual(old.stdout, run('--abi', '66').stdout)
            # Real hardening options must remain in the current policy.
            config.write_text(payload.replace('CONFIG_GCC_PLUGIN_RANDSTRUCT=y',
                                              '# CONFIG_GCC_PLUGIN_RANDSTRUCT is not set'))
            self.assertNotEqual(current.stdout, run('--abi', '69').stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
