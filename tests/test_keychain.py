"""Keychain storage of the API secret. Never touches the login keychain."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from utils import keychain

SECRET = '-----BEGIN EC PRIVATE KEY-----\\nAB+/=xyz 123\\n-----END EC PRIVATE KEY-----'


class SecretNeverOnCommandLineTests(unittest.TestCase):

    def test_store_passes_secret_only_on_stdin_hex_encoded(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw.get('input')))
            if cmd[1] == 'find-generic-password':
                return subprocess.CompletedProcess(cmd, 0, SECRET + '\n', '')
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with mock.patch.object(keychain, 'available', return_value=True), \
             mock.patch.object(keychain.subprocess, 'run', fake_run):
            keychain.store_secret(SECRET)
        for cmd, stdin in calls:
            self.assertFalse(any('PRIVATE' in part or 'AB+/=' in part for part in cmd), cmd)
            self.assertNotIn('PRIVATE', stdin or '')
        self.assertIn(SECRET.encode().hex(), calls[0][1])

    def test_unverified_write_is_an_error(self):
        def fake_run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 44 if cmd[1] == 'find-generic-password' else 0, '', '')
        with mock.patch.object(keychain, 'available', return_value=True), \
             mock.patch.object(keychain.subprocess, 'run', fake_run), \
             self.assertRaises(keychain.KeychainError):
            keychain.store_secret(SECRET)

    def test_multi_line_secret_is_rejected(self):
        with mock.patch.object(keychain, 'available', return_value=True), \
             self.assertRaises(keychain.KeychainError):
            keychain.store_secret('line1\nline2')


@unittest.skipUnless(keychain.available(), "macOS Keychain only")
class TemporaryKeychainTests(unittest.TestCase):
    """Round trip through the real `security` tool, in a throwaway keychain file."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.kc = str(Path(self.dir.name) / 'test.keychain-db')
        subprocess.run([str(keychain.SECURITY), 'create-keychain', '-p', 'test', self.kc],
                       check=True, capture_output=True)

    def tearDown(self):
        subprocess.run([str(keychain.SECURITY), 'delete-keychain', self.kc], capture_output=True)
        self.dir.cleanup()

    def test_store_read_and_replace(self):
        self.assertIsNone(keychain.read_secret(self.kc))
        keychain.store_secret(SECRET, self.kc)
        self.assertEqual(keychain.read_secret(self.kc), SECRET)
        keychain.store_secret('replacement-secret-value', self.kc)
        self.assertEqual(keychain.read_secret(self.kc), 'replacement-secret-value')


if __name__ == '__main__':
    unittest.main()
