"""CoinbaseExchange adapter: SDK response parsing and error handling."""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from core.exchange import CoinbaseExchange, ExchangeError, SimulatedExchange
from tests.fakes import FakeRestClient
from utils.validators import register_secret


def soon():
    return datetime.now(timezone.utc) + timedelta(minutes=5)


class ExchangeAdapterTests(unittest.TestCase):

    def test_successful_placement_returns_order_id(self):
        ex = CoinbaseExchange(FakeRestClient(), 0)
        r = ex.place_post_only_buy('cid', 'ETH-USD', D('0.1'), D('100'), soon())
        self.assertTrue(r.success)
        self.assertEqual(r.order_id, 'o1')

    def test_order_is_post_only_and_good_til_date(self):
        rest, sent = FakeRestClient(), {}
        rest.limit_order_gtd_buy = lambda **kw: sent.update(kw) or SimpleNamespace(
            success=True, success_response={'order_id': 'o1'})
        expiry = datetime(2026, 12, 5, 10, 30, 15, 999000, tzinfo=timezone(timedelta(hours=-5)))
        CoinbaseExchange(rest, 0).place_post_only_buy('cid', 'ETH-USD', D('0.1'), D('100'), expiry)
        self.assertIs(sent['post_only'], True)
        self.assertEqual(sent['end_time'], '2026-12-05T15:30:15Z')   # RFC 3339, UTC

    def test_expiry_without_a_timezone_is_refused(self):
        with self.assertRaises(ValueError):
            SimulatedExchange(CoinbaseExchange(FakeRestClient(), 0)).place_post_only_buy(
                'cid', 'ETH-USD', D('0.1'), D('100'), datetime(2026, 12, 5, 10, 30))

    def test_rejection_is_a_result_not_an_exception(self):
        rest = FakeRestClient()
        rest.limit_order_gtd_buy = lambda **kw: SimpleNamespace(
            success=False, error_response={'error': 'INVALID_LIMIT_PRICE_POST_ONLY'})
        r = CoinbaseExchange(rest, 0).place_post_only_buy('cid', 'ETH-USD', D('0.1'), D('100'), soon())
        self.assertFalse(r.success)
        self.assertIn('POST_ONLY', r.error)

    def test_transport_error_raises_sanitized_exchange_error(self):
        register_secret('super-secret-value-xyz')
        rest = FakeRestClient()

        def boom(**kw):
            raise ConnectionError("failed with super-secret-value-xyz")
        rest.limit_order_gtd_buy = boom
        with self.assertRaises(ExchangeError) as cm:
            CoinbaseExchange(rest, 0).place_post_only_buy('cid', 'ETH-USD', D('0.1'), D('100'), soon())
        self.assertNotIn('super-secret-value-xyz', str(cm.exception))

    def test_usd_balance_is_summed_across_pages(self):
        rest = FakeRestClient()
        pages = [
            SimpleNamespace(accounts=[SimpleNamespace(currency='BTC', available_balance={'value': '1'})],
                            has_next=True, cursor='p2'),
            SimpleNamespace(accounts=[SimpleNamespace(currency='USD', available_balance={'value': '12.34'})],
                            has_next=False, cursor=None),
        ]
        rest.get_accounts = lambda limit, cursor: pages[0 if cursor is None else 1]
        self.assertEqual(CoinbaseExchange(rest, 0).usd_available(), D('12.34'))

    def test_missing_usd_account_raises(self):
        rest = FakeRestClient()
        rest.get_accounts = lambda limit, cursor: SimpleNamespace(accounts=[], has_next=False, cursor=None)
        with self.assertRaises(ExchangeError):
            CoinbaseExchange(rest, 0).usd_available()

    def test_order_snapshot_and_open_orders(self):
        rest = FakeRestClient()
        ex = CoinbaseExchange(rest, 0)
        ex.place_post_only_buy('cid-1', 'ETH-USD', D('1'), D('100'), soon())
        rest.fill('o1', 0.25)
        snap = ex.get_order('o1')
        self.assertEqual((snap.status, snap.filled_size, snap.filled_value), ('OPEN', D('0.25'), D('25.00')))
        self.assertEqual([o.client_order_id for o in ex.list_open_orders(['ETH-USD'])], ['cid-1'])

    def test_product_spec_parsed_to_decimals(self):
        spec = CoinbaseExchange(FakeRestClient(), 0).get_product_spec('ETH-USD')
        self.assertEqual(spec.price_increment, D('0.01'))
        self.assertTrue(spec.accepts_new_orders)


class SimulatedExchangeTests(unittest.TestCase):

    def test_orders_are_simulated_and_reads_pass_through(self):
        rest = FakeRestClient()
        sim = SimulatedExchange(CoinbaseExchange(rest, 0))
        r = sim.place_post_only_buy('cid', 'ETH-USD', D('0.5'), D('100'), soon())
        self.assertEqual(rest.placed, [], "dry run must never send an order")
        snap = sim.get_order(r.order_id)
        self.assertEqual((snap.status, snap.filled_value), ('FILLED', D('50.0')))
        self.assertEqual(sim.list_open_orders(['ETH-USD']), [])
        self.assertEqual(sim.usd_available(), D('1000'))
        sim.cancel_orders([r.order_id])
        self.assertEqual(rest.cancelled, [])


if __name__ == '__main__':
    unittest.main()
