"""
Offline tests for the trading engine using a fake exchange (no network).

Run: .venv/bin/python -m unittest discover -s tests -v
"""

import threading
import unittest
from decimal import Decimal
from types import SimpleNamespace

from core.market_data import MarketDataProvider
from core.order_manager import TradingEngine, size_for_quote
from core.precision import ProductCatalog
from models.types import CircuitBreakerConfig, TradingConfig, WebSocketConfig
from strategies.limit_price import TopOfBookStrategy
from utils.validators import redact, register_secret

D = Decimal
PID = 'ETH-USD'
SPEC = {
    'product_id': PID, 'status': 'online',
    'base_min_size': '0.00000001', 'base_max_size': '1000',
    'quote_min_size': '1', 'quote_max_size': '1000000',
    'base_increment': '0.00000001', 'quote_increment': '0.01', 'price_increment': '0.01',
}


class FakeExchange:
    """Minimal stand-in for coinbase RESTClient."""

    def __init__(self):
        self.orders = {}          # order_id -> dict
        self.placed = []
        self.cancelled = []
        self.fail_next_place_after_landing = False
        self.lock = threading.Lock()
        self.n = 0

    def limit_order_gtc_buy(self, client_order_id, product_id, base_size, limit_price, post_only):
        assert post_only is True
        with self.lock:
            self.n += 1
            oid = f"o{self.n}"
            self.orders[oid] = dict(order_id=oid, client_order_id=client_order_id, product_id=product_id,
                                    size=D(base_size), price=D(limit_price), status='OPEN',
                                    filled_size=D(0), filled_value=D(0))
            self.placed.append(oid)
            if self.fail_next_place_after_landing:
                self.fail_next_place_after_landing = False
                raise TimeoutError("read timed out")
        return SimpleNamespace(success=True, success_response={'order_id': oid})

    def fill(self, oid, fraction):
        o = self.orders[oid]
        o['filled_size'] = (o['size'] * D(str(fraction))).quantize(D('0.00000001'))
        o['filled_value'] = o['filled_size'] * o['price']
        if o['filled_size'] >= o['size']:
            o['status'] = 'FILLED'

    def get_order(self, order_id):
        o = self.orders[order_id]
        return SimpleNamespace(order=SimpleNamespace(
            status=o['status'], filled_size=str(o['filled_size']), filled_value=str(o['filled_value'])))

    def cancel_orders(self, order_ids):
        for oid in order_ids:
            self.cancelled.append(oid)
            if self.orders[oid]['status'] == 'OPEN':
                self.orders[oid]['status'] = 'CANCELLED'
        return SimpleNamespace(results=[])

    def list_orders(self, product_ids, order_status, limit, cursor):
        orders = [SimpleNamespace(order_id=o['order_id'], client_order_id=o['client_order_id'])
                  for o in self.orders.values()
                  if o['status'] == 'OPEN' and o['product_id'] in product_ids]
        return SimpleNamespace(orders=orders, has_next=False, cursor=None)


def make(exchange, max_time=3.0, threshold='99'):
    md = MarketDataProvider(exchange, 'k' * 20, 's' * 20, [PID],
                            WebSocketConfig(5, 60, 15))
    set_book(md, '100.00', '100.10')
    cfg = TradingConfig(max_chase_time=max_time, max_reprices=10, min_api_interval=0,
                        loop_interval=0.01, min_reprice_interval=0.05, order_poll_interval=0.05,
                        completion_threshold_percentage=D(threshold), max_concurrent_products=1)
    engine = TradingEngine(exchange, md, ProductCatalog({PID: SPEC}), cfg,
                           CircuitBreakerConfig(5, 3), threading.Event())
    return md, engine


def set_book(md, bid, ask):
    md._process_l2({'events': [{'type': 'snapshot', 'product_id': PID, 'updates': [
        {'side': 'bid', 'price_level': bid, 'new_quantity': '1'},
        {'side': 'offer', 'price_level': ask, 'new_quantity': '1'},
    ]}]})


def run_in_thread(engine, amount='100'):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault('r', engine.execute_trade(PID, D(amount), SPEC)))
    t.start()
    return t, out


def wait_for(cond, timeout=2.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class EngineTests(unittest.TestCase):

    def test_partial_fill_is_not_double_counted_at_timeout(self):
        """Old bug: a 40% partial fill was counted 3x in the final checks -> false success."""
        ex = FakeExchange()
        md, engine = make(ex, max_time=0.5)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        ex.fill(ex.placed[0], 0.4)
        t.join(5)
        r = out['r']
        self.assertFalse(r.success)
        self.assertAlmostEqual(float(r.completion_percentage), 40.0, delta=0.5)
        self.assertEqual(ex.orders[ex.placed[0]]['status'], 'CANCELLED')

    def test_partial_fill_keeps_order_resting_then_completes(self):
        ex = FakeExchange()
        md, engine = make(ex)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        oid = ex.placed[0]
        ex.fill(oid, 0.5)
        import time; time.sleep(0.3)
        self.assertEqual(len(ex.placed), 1, "partial fill must not trigger cancel/replace")
        ex.fill(oid, 1)
        t.join(5)
        self.assertTrue(out['r'].success)
        self.assertLessEqual(out['r'].filled_value, D('100'))

    def test_reprice_only_when_outbid_and_fills_during_cancel_are_counted(self):
        ex = FakeExchange()
        md, engine = make(ex)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        first = ex.placed[0]
        self.assertEqual(ex.orders[first]['price'], D('100.09'))

        # Book moves down / we're still best: no reprice
        set_book(md, '100.09', '100.20')
        import time; time.sleep(0.2)
        self.assertEqual(len(ex.placed), 1)

        # Someone outbids us; 30% filled right before cancel
        ex.fill(first, 0.3)
        set_book(md, '100.15', '100.20')
        self.assertTrue(wait_for(lambda: len(ex.placed) >= 2))
        second = ex.placed[1]
        self.assertEqual(ex.orders[second]['price'], D('100.19'))
        # Second order must only cover the remaining ~70%
        remaining_value = ex.orders[second]['size'] * ex.orders[second]['price']
        self.assertLessEqual(remaining_value, D('100') - ex.orders[first]['filled_value'])
        ex.fill(second, 1)
        t.join(5)
        self.assertTrue(out['r'].success)
        self.assertLessEqual(out['r'].filled_value, D('100'))

    def test_ambiguous_placement_adopts_existing_order(self):
        ex = FakeExchange()
        ex.fail_next_place_after_landing = True
        md, engine = make(ex)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        import time; time.sleep(0.2)
        self.assertEqual(len(ex.placed), 1, "must not place a duplicate after a timeout")
        ex.fill(ex.placed[0], 1)
        t.join(5)
        self.assertTrue(out['r'].success)

    def test_cleanup_cancels_only_this_runs_orders(self):
        ex = FakeExchange()
        md, engine = make(ex)
        ex.orders['foreign'] = dict(order_id='foreign', client_order_id='someone-else', product_id=PID,
                                    size=D(1), price=D(1), status='OPEN',
                                    filled_size=D(0), filled_value=D(0))
        engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), engine.orders.new_client_order_id())
        engine.cleanup_open_orders([PID])
        self.assertEqual(ex.orders['foreign']['status'], 'OPEN')
        self.assertEqual(ex.orders['o1']['status'], 'CANCELLED')

    def test_stop_event_cancels_and_returns(self):
        ex = FakeExchange()
        md, engine = make(ex, max_time=30)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        engine.stop_event.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(ex.orders[ex.placed[0]]['status'], 'CANCELLED')


class UnitTests(unittest.TestCase):

    def test_size_rounds_down(self):
        size = size_for_quote(D('1.33'), D('3.00'), D('0.01'))
        self.assertEqual(size, D('0.44'))  # 0.4433 -> 0.44, never 0.45
        self.assertLessEqual(size * D('3.00'), D('1.33'))

    def test_price_always_below_ask(self):
        s = TopOfBookStrategy()
        for bid, ask in [('100.00', '100.01'), ('100.00', '100.50'), ('100.00', '100.005')]:
            price, _ = s.calculate(D(bid), D(ask), D('0.01'))
            self.assertLess(price, D(ask))
            self.assertEqual(price % D('0.01'), 0)

    def test_redaction(self):
        pem = "-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIabcdefghijklmnopqrstuvwxyz0123456789\n-----END EC PRIVATE KEY-----\n"
        register_secret(pem)
        self.assertNotIn('MHcCAQEE', redact(f"error with {pem}"))
        self.assertNotIn('MHcCAQEE', redact("partial MHcCAQEEIabcdefghijklmnopqrstuvwxyz0123456789"))
        self.assertNotIn('xyz123secret', redact("api_secret=xyz123secret"))
        self.assertNotIn('abc', redact("organizations/abc-1/apiKeys/def-2").replace('***', ''))


if __name__ == '__main__':
    unittest.main()
