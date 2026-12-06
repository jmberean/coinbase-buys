"""Configuration loading and validation."""

import os
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from config.settings import (
    ConfigurationError,
    check_env_file_permissions,
    load_api_config,
    load_portfolio_config,
    load_trading_config,
    move_secret_to_keychain,
)
from utils import keychain


class ConfigTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, name, text, mode=0o600):
        p = self.path / name
        p.write_text(text)
        os.chmod(p, mode)
        return p

    def test_portfolio_values_are_exact_decimals(self):
        p = self.write('p.yaml', "portfolio:\n  ETH-USD: 0.33\n  SOL-USD: 0.67\ntotal_investment: 10\n")
        cfg = load_portfolio_config(p)
        self.assertEqual(cfg.allocation['ETH-USD'], D('0.33'))
        self.assertEqual(cfg.total_investment, D('10'))

    def test_portfolio_rejects_bad_sum_and_bad_ids(self):
        p = self.write('p.yaml', "portfolio:\n  ETH-USD: 0.5\n  btc: 0.2\ntotal_investment: 10\n")
        with self.assertRaises(ConfigurationError) as cm:
            load_portfolio_config(p)
        self.assertIn('sums to', str(cm.exception))
        self.assertIn('Invalid product ID', str(cm.exception))

    def test_portfolio_rejects_per_asset_below_minimum(self):
        p = self.write('p.yaml', "portfolio:\n  ETH-USD: 0.5\n  SOL-USD: 0.5\ntotal_investment: 1\n")
        with self.assertRaises(ConfigurationError):
            load_portfolio_config(p)

    def test_amounts_format(self):
        p = self.write('o.yaml', "amounts:\n  BTC-USD: 25\n  ETH-USD: 10.50\n")
        cfg = load_portfolio_config(p)
        self.assertEqual(cfg.amounts, {'BTC-USD': D('25'), 'ETH-USD': D('10.50')})
        self.assertEqual(cfg.total_investment, D('35.50'))

    def test_amounts_format_rejects_small_and_bad_ids(self):
        p = self.write('o.yaml', "amounts:\n  BTC-USD: 0.5\n  eth: 5\n")
        with self.assertRaises(ConfigurationError) as cm:
            load_portfolio_config(p)
        self.assertIn('below the $1.01 minimum', str(cm.exception))
        self.assertIn('Invalid product ID', str(cm.exception))

    def test_trading_defaults(self):
        p = self.write('c.yaml', "trading: {}\nsafety:\n  dry_run: true\n")
        cfg = load_trading_config(p)
        self.assertTrue(cfg['safety'].dry_run)
        self.assertEqual(cfg['trading'].completion_threshold_percentage, D('99.0'))
        self.assertEqual(cfg['trading'].max_concurrent_products, 10)

    def test_force_ipv4_defaults_on(self):
        p = self.write('c.yaml', "trading: {}\n")
        self.assertTrue(load_trading_config(p)['network'].force_ipv4)

    def test_force_ipv4_resolves_only_ipv4(self):
        import socket
        from utils.network import force_ipv4, restore_default_resolution
        force_ipv4()
        try:
            families = {r[0] for r in socket.getaddrinfo('localhost', 443)}
            self.assertEqual(families, {socket.AF_INET})
        finally:
            restore_default_resolution()

    def test_sdk_logger_handlers_are_replaced(self):
        import logging
        from coinbase.rest import RESTClient  # noqa: F401  (creates SDK loggers)
        from utils.logging import setup_logger
        root_handlers = logging.getLogger().handlers[:]
        try:
            setup_logger(self.path / 'logs', 'INFO', False, 0)
            sdk = [n for n in logging.root.manager.loggerDict if n.startswith('coinbase')]
            self.assertTrue(sdk)
            for name in sdk:
                self.assertEqual(logging.getLogger(name).handlers, [], name)
            self.assertEqual(oct((self.path / 'logs').stat().st_mode & 0o777), '0o700')
        finally:
            for h in logging.getLogger().handlers:
                h.close()
            logging.getLogger().handlers[:] = root_handlers

    def test_api_secret_escaped_newlines_are_expanded(self):
        p = self.write('.env', 'COINBASE_API_KEY=organizations/x/apiKeys/y\n'
                               'COINBASE_API_SECRET="-----BEGIN EC PRIVATE KEY-----\\nABC\\n-----END EC PRIVATE KEY-----"\n')
        cfg = load_api_config(p, read_keychain=self.fail_if_called)
        self.assertIn('\nABC\n', cfg.api_secret)
        self.assertEqual(cfg.secret_source, '.env')

    def test_api_missing_values_rejected(self):
        p = self.write('.env', 'COINBASE_API_KEY=\n')
        with self.assertRaises(ConfigurationError):
            load_api_config(p, read_keychain=lambda: None)

    def test_env_permission_warning(self):
        loose = self.write('.env', 'x', 0o644)
        tight = self.write('.env2', 'x', 0o600)
        self.assertTrue(check_env_file_permissions(loose))
        self.assertFalse(check_env_file_permissions(tight))

    def fail_if_called(self):
        raise AssertionError("Keychain must not be read when .env has the secret")

    def test_api_secret_comes_from_keychain_when_env_has_none(self):
        p = self.write('.env', 'COINBASE_API_KEY=organizations/x/apiKeys/y\n')
        cfg = load_api_config(p, read_keychain=lambda: '-----BEGIN EC PRIVATE KEY-----\\nABC\\n-----END')
        self.assertEqual(cfg.secret_source, 'keychain')
        self.assertIn('\nABC\n', cfg.api_secret)

    def test_api_secret_missing_everywhere_is_rejected(self):
        p = self.write('.env', 'COINBASE_API_KEY=organizations/x/apiKeys/y\n')
        with self.assertRaises(ConfigurationError) as cm:
            load_api_config(p, read_keychain=lambda: None)
        self.assertIn('Keychain', str(cm.exception))

    def test_keychain_read_error_is_a_configuration_error(self):
        p = self.write('.env', 'COINBASE_API_KEY=organizations/x/apiKeys/y\n')

        def broken():
            raise keychain.KeychainError("Keychain read failed (security exit 51)")
        with self.assertRaises(ConfigurationError):
            load_api_config(p, read_keychain=broken)


class MoveSecretToKeychainTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = Path(self.dir.name) / '.env'
        self.stored = []

    def tearDown(self):
        self.dir.cleanup()

    def move(self, text):
        self.env.write_text(text)
        os.chmod(self.env, 0o600)
        with mock.patch.object(keychain, 'store_secret', lambda s, k=None: self.stored.append(s)):
            return move_secret_to_keychain(self.env)

    def test_one_line_secret_is_stored_and_removed_from_env(self):
        msg = self.move('# my key\nCOINBASE_API_KEY=organizations/x/apiKeys/y\n'
                        'COINBASE_API_SECRET="-----BEGIN EC PRIVATE KEY-----\\nABCDEFGHIJKLMNOPQRST\\n-----END EC PRIVATE KEY-----\\n"\n')
        self.assertEqual(self.stored, ['-----BEGIN EC PRIVATE KEY-----\\nABCDEFGHIJKLMNOPQRST\\n-----END EC PRIVATE KEY-----'])
        self.assertEqual(self.env.read_text(), '# my key\nCOINBASE_API_KEY=organizations/x/apiKeys/y\n')
        self.assertEqual(oct(self.env.stat().st_mode & 0o777), '0o600')
        self.assertIn('removed from .env', msg)

    def test_multi_line_secret_is_stored_but_env_left_for_the_user(self):
        original = ('COINBASE_API_KEY=organizations/x/apiKeys/y\n'
                    'COINBASE_API_SECRET="-----BEGIN EC PRIVATE KEY-----\nABCDEFGHIJKLMNOPQRST\n-----END EC PRIVATE KEY-----"\n')
        msg = self.move(original)
        self.assertEqual(self.stored, ['-----BEGIN EC PRIVATE KEY-----\\nABCDEFGHIJKLMNOPQRST\\n-----END EC PRIVATE KEY-----'])
        self.assertEqual(self.env.read_text(), original)
        self.assertIn('yourself', msg)

    def test_commented_copy_of_secret_is_reported(self):
        msg = self.move('COINBASE_API_KEY=organizations/x/apiKeys/y\n'
                        '# COINBASE_API_SECRET=abcdefghijklmnopqrstuvwxyz0123\n'
                        'COINBASE_API_SECRET=abcdefghijklmnopqrstuvwxyz0123\n')
        self.assertIn('still contains a copy', msg)

    def test_no_secret_in_env_is_an_error(self):
        with self.assertRaises(ConfigurationError):
            self.move('COINBASE_API_KEY=organizations/x/apiKeys/y\n')
        self.assertEqual(self.stored, [])

    def test_env_is_untouched_when_keychain_store_fails(self):
        original = 'COINBASE_API_KEY=k\nCOINBASE_API_SECRET=abcdefghijklmnopqrstuvwxyz\n'
        self.env.write_text(original)

        def fail(s, k=None):
            raise keychain.KeychainError("Keychain write could not be verified")
        with mock.patch.object(keychain, 'store_secret', fail), self.assertRaises(ConfigurationError):
            move_secret_to_keychain(self.env)
        self.assertEqual(self.env.read_text(), original)


if __name__ == '__main__':
    unittest.main()
