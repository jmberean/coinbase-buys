"""End-to-end run of main() against the fake exchange (no network, no WebSocket)."""

import json
import threading
import unittest
from decimal import Decimal as D
from unittest import mock

import main
from core.market_data import MarketDataProvider
from models.types import (
    APIConfig, CircuitBreakerConfig, LoggingConfig, NetworkConfig, PortfolioConfig,
    SafetyConfig, TradingConfig, WebSocketConfig,
)
from tests.fakes import FakeRestClient

PRODUCTS = {'ETH-USD': D('0.5'), 'SOL-USD': D('0.5')}


def make_config(dry_run=False, health=True, total='20'):
    return {
        'api': APIConfig('organizations/x/apiKeys/y', 'secret-value-123456'),
        'portfolio': PortfolioConfig(dict(PRODUCTS), D(total)),
        'env_warnings': [],
        'trading': TradingConfig(max_chase_time=5, max_reprices=5, min_api_interval=0, loop_interval=0.01,
                                 min_reprice_interval=0.05, order_poll_interval=0.05,
                                 completion_threshold_percentage=D('99'), max_concurrent_products=10),
        'circuit_breaker': CircuitBreakerConfig(5, 3),
        'websocket': WebSocketConfig(1, 60, 15),
        'network': NetworkConfig(force_ipv4=False),
        'logging': LoggingConfig('WARNING', 'logs', False, 0),
        'safety': SafetyConfig(dry_run=dry_run, allocation_tolerance=0.01, enable_health_checks=health),
    }


def fake_start(self):
    """Replace the WebSocket connection with an injected book snapshot."""
    for pid in self.products:
        self._on_message(json.dumps({"channel": "l2_data", "events": [{
            "type": "snapshot", "product_id": pid, "updates": [
                {"side": "bid", "price_level": "100.00", "new_quantity": "1"},
                {"side": "offer", "price_level": "100.10", "new_quantity": "1"}]}]}))


class MainEndToEndTests(unittest.TestCase):

    def run_main(self, config, rest):
        main.stop_event.clear()
        with mock.patch.object(main, 'load_all_config', return_value=config), \
             mock.patch.object(main, 'RESTClient', return_value=rest), \
             mock.patch.object(main, 'setup_logger'), \
             mock.patch.object(MarketDataProvider, 'start', fake_start), \
             mock.patch.object(MarketDataProvider, 'stop', lambda self: None):
            return main.main([])

    def test_buys_all_products_post_only(self):
        rest = FakeRestClient(auto_fill=True)
        self.assertEqual(self.run_main(make_config(), rest), 0)
        bought = {o['product_id']: o['filled_value'] for o in rest.orders.values()}
        self.assertEqual(set(bought), set(PRODUCTS))
        for value in bought.values():
            self.assertLessEqual(value, D('10'))
            self.assertGreaterEqual(value, D('9.90'))

    def test_insufficient_balance_aborts_before_trading(self):
        rest = FakeRestClient(auto_fill=True, usd='5')
        self.assertEqual(self.run_main(make_config(), rest), 1)
        self.assertEqual(rest.placed, [])

    def test_balance_check_includes_maker_fee(self):
        # $20 order + 0.4% fee = $20.08 > $20.05 available
        rest = FakeRestClient(auto_fill=True, usd='20.05')
        self.assertEqual(self.run_main(make_config(), rest), 1)
        self.assertEqual(rest.placed, [])
        rest = FakeRestClient(auto_fill=True, usd='20.08')
        self.assertEqual(self.run_main(make_config(), rest), 0)

    def test_second_concurrent_run_is_refused(self):
        held = main.acquire_run_lock()
        self.assertIsNotNone(held)
        try:
            rest = FakeRestClient(auto_fill=True)
            self.assertEqual(self.run_main(make_config(), rest), 1)
            self.assertEqual(rest.placed, [])
        finally:
            held.close()
        self.assertEqual(self.run_main(make_config(), FakeRestClient(auto_fill=True)), 0)

    def test_balance_flag_prints_json(self):
        import io, contextlib
        rest = FakeRestClient(usd='123.45', maker_fee='0.0025')
        out = io.StringIO()
        main.stop_event.clear()
        with mock.patch.object(main, 'load_all_config', return_value=make_config()), \
             mock.patch.object(main, 'RESTClient', return_value=rest), \
             contextlib.redirect_stdout(out):
            self.assertEqual(main.main(['--balance']), 0)
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1]),
                         {"usd_available": "123.45", "maker_fee_rate": "0.0025"})
        self.assertEqual(rest.placed, [])

    def test_unfilled_orders_are_cancelled_and_exit_code_signals_failure(self):
        rest = FakeRestClient(auto_fill=False)
        cfg = make_config()
        cfg['trading'].max_chase_time = 0.3
        self.assertEqual(self.run_main(cfg, rest), 2)
        self.assertTrue(rest.placed)
        self.assertTrue(all(o['status'] == 'CANCELLED' for o in rest.orders.values()))

    def test_dry_run_places_no_real_orders(self):
        rest = FakeRestClient(auto_fill=True)
        self.assertEqual(self.run_main(make_config(dry_run=True), rest), 0)
        self.assertEqual(rest.placed, [])


class CliTests(unittest.TestCase):

    def test_mode_flags(self):
        self.assertIsNone(main.parse_args([]).dry_run)
        self.assertTrue(main.parse_args(['--dry-run']).dry_run)
        self.assertFalse(main.parse_args(['--live']).dry_run)
        with self.assertRaises(SystemExit):
            main.parse_args(['--live', '--dry-run'])

    def test_exact_amounts_are_bought(self):
        rest = FakeRestClient(auto_fill=True)
        cfg = make_config()
        cfg['portfolio'] = PortfolioConfig(
            allocation={'ETH-USD': D('0.75'), 'SOL-USD': D('0.25')},
            total_investment=D('20'), amounts={'ETH-USD': D('15'), 'SOL-USD': D('5')})
        self.assertEqual(MainEndToEndTests.run_main(self, cfg, rest), 0)
        bought = {o['product_id']: o['filled_value'] for o in rest.orders.values()}
        self.assertGreaterEqual(bought['ETH-USD'], D('14.90'))
        self.assertLessEqual(bought['SOL-USD'], D('5'))


if __name__ == '__main__':
    unittest.main()
