"""
Offline tests for the trading engine using a fake exchange (no network).

Run: .venv/bin/python -m unittest discover -s tests -v
"""

import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from core.exchange import CoinbaseExchange
from core.market_data import MarketDataProvider
from core.order_manager import ORDER_EXPIRY_MARGIN, PLACE_ATTEMPTS, TradingEngine, size_for_quote
from core.products import ProductCatalog
from models.types import CircuitBreakerConfig, ProductSpec, TradingConfig, WebSocketConfig
from strategies.limit_price import TopOfBookStrategy
from utils.validators import redact, register_secret

from tests.fakes import SPEC_FIELDS, FakeRestClient as FakeExchange

D = Decimal
PID = 'ETH-USD'
SPEC = ProductSpec.parse(PID, SPEC_FIELDS)


def make(exchange, max_time=3.0, threshold='99'):
    exchange = CoinbaseExchange(exchange, 0)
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


def soon():
    return datetime.now(timezone.utc) + timedelta(minutes=5)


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
        engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), engine.orders.new_client_order_id(), soon())
        engine.cleanup_open_orders([PID])
        self.assertEqual(ex.orders['foreign']['status'], 'OPEN')
        self.assertEqual(ex.orders['o1']['status'], 'CANCELLED')

    def test_cleanup_that_cannot_list_orders_says_so(self):
        ex = FakeExchange()
        md, engine = make(ex)
        def down(*a, **k):
            raise ConnectionError("network down")
        ex.list_orders = down
        with self.assertLogs('core.order_manager', level='ERROR') as logs, \
             mock.patch('core.order_manager.time.sleep'):
            engine.cleanup_open_orders([PID])
        self.assertIn("Could not check Coinbase for open orders", "\n".join(logs.output))

    def test_every_order_expires_shortly_after_the_time_limit(self):
        """Good-til-date: an order orphaned by a crash or lost network is cancelled by Coinbase."""
        ex = FakeExchange()
        md, engine = make(ex, max_time=3.0)
        started = datetime.now(timezone.utc)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        expiry = ex.orders[ex.placed[0]]['end_time']
        latest = started + timedelta(seconds=3.0 + ORDER_EXPIRY_MARGIN + 1)
        self.assertGreater(expiry, started + timedelta(seconds=3.0 + ORDER_EXPIRY_MARGIN - 2))
        self.assertLessEqual(expiry, latest)
        engine.stop_event.set()
        t.join(5)

    def test_stop_event_cancels_and_returns(self):
        ex = FakeExchange()
        md, engine = make(ex, max_time=30)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        engine.stop_event.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(ex.orders[ex.placed[0]]['status'], 'CANCELLED')


class DuplicateSafetyTests(unittest.TestCase):
    """Network failures at the worst moment must never lead to buying twice."""

    def test_order_that_filled_instantly_during_timeout_is_adopted(self):
        ex = FakeExchange()
        ex.auto_fill = True                      # fills before we hear back
        ex.fail_next_place_after_landing = True  # ...and the response times out
        md, engine = make(ex)
        r = engine.execute_trade(PID, D('100'), SPEC)
        self.assertTrue(r.success)
        self.assertEqual(len(ex.placed), 1, "an instantly-filled order must not be placed again")

    def test_unknown_placement_outcome_stops_instead_of_retrying(self):
        ex = FakeExchange()
        ex.fail_next_place_after_landing = True
        def lookup_fails(*a, **k):
            raise ConnectionError("network down")
        ex.list_orders = lookup_fails
        md, engine = make(ex)
        r = engine.execute_trade(PID, D('100'), SPEC)
        self.assertFalse(r.success)
        self.assertIn("placement outcome unknown", r.error_message)
        self.assertEqual(len(ex.placed), 1)

    def test_order_missing_from_the_list_after_a_timeout_is_resent_not_duplicated(self):
        """The order landed, the reply was lost, and the first lookup misses it (list lag)."""
        ex = FakeExchange()
        ex.fail_next_place_after_landing = True
        ex.new_orders_unlisted_for = 1
        md, engine = make(ex)
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: len(ex.sends) >= 2, timeout=5))
        import time; time.sleep(0.3)
        self.assertEqual(len(ex.placed), 1, "a lagging list must not lead to a second order")
        self.assertEqual(ex.sends[0], ex.sends[1], "the resend must reuse the client_order_id")
        ex.fill(ex.placed[0], 1)
        t.join(5)
        self.assertTrue(out['r'].success)
        self.assertLessEqual(out['r'].filled_value, D('100'))

    def test_duplicate_id_reported_as_an_error_is_adopted(self):
        ex = FakeExchange()
        ex.fail_next_place_after_landing = True
        ex.new_orders_unlisted_for = 1
        ex.duplicate_reply = 'error'
        md, engine = make(ex)
        cid = engine.orders.new_client_order_id()
        with mock.patch('core.order_manager.RESEND_DELAY', 0):
            r = engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), cid, soon())
        self.assertEqual((r.success, r.order_id), (True, 'o1'))
        self.assertEqual(ex.sends, [cid, cid])
        self.assertEqual(len(ex.placed), 1)

    def test_request_lost_before_landing_is_resent_with_the_same_id(self):
        ex = FakeExchange()
        ex.fail_next_place_before_landing = True
        md, engine = make(ex)
        cid = engine.orders.new_client_order_id()
        with mock.patch('core.order_manager.RESEND_DELAY', 0):
            r = engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), cid, soon())
        self.assertTrue(r.success)
        self.assertEqual(ex.sends, [cid, cid])
        self.assertEqual(len(ex.placed), 1)

    def test_rejected_resend_is_a_plain_rejection(self):
        """No answer, nothing landed, then Coinbase rejects the resend: the job may move on."""
        from types import SimpleNamespace
        ex = FakeExchange()
        replies = iter([ConnectionError("connection reset"),
                        SimpleNamespace(success=False, error_response={'error': 'INVALID_LIMIT_PRICE_POST_ONLY'})])
        def place(**kw):
            ex.sends.append(kw['client_order_id'])
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply
        ex.limit_order_gtd_buy = place
        md, engine = make(ex)
        with mock.patch('core.order_manager.RESEND_DELAY', 0):
            r = engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), 'cid-1', soon())
        self.assertFalse(r.success)
        self.assertFalse(r.outcome_unknown)
        self.assertIn('POST_ONLY', r.error)
        self.assertEqual(ex.sends, ['cid-1', 'cid-1'])

    def test_no_answer_to_any_resend_is_unknown(self):
        ex = FakeExchange()
        def no_answer(**kw):
            ex.sends.append(kw['client_order_id'])
            raise TimeoutError("read timed out")
        ex.limit_order_gtd_buy = no_answer
        md, engine = make(ex)
        with mock.patch('core.order_manager.RESEND_DELAY', 0):
            r = engine.orders.place_post_only_buy(PID, D('0.1'), D('100'), 'cid-1', soon())
        self.assertTrue(r.outcome_unknown)
        self.assertEqual(ex.sends, ['cid-1'] * PLACE_ATTEMPTS, "every resend reuses the client_order_id")
        self.assertEqual(ex.placed, [])

    def test_unconfirmed_cancel_does_not_place_a_second_order(self):
        ex = FakeExchange()
        md, engine = make(ex)
        ex.cancel_orders = lambda order_ids: None          # cancel silently does nothing
        t, out = run_in_thread(engine)
        self.assertTrue(wait_for(lambda: ex.placed))
        set_book(md, '100.15', '100.20')                   # outbid -> tries to reprice
        t.join(15)
        self.assertEqual(len(ex.placed), 1, "must not re-place while the old order may be live")
        self.assertIn("could not confirm", out['r'].error_message)
        self.assertIn("may still be open", out['r'].error_message)


class RejectionTests(unittest.TestCase):

    def reject_with(self, ex, error):
        from types import SimpleNamespace
        def place(**kw):
            ex.placed.append('rejected')
            return SimpleNamespace(success=False, error_response={'error': error})
        ex.limit_order_gtd_buy = place

    def test_post_only_rejections_retry_then_trip_breaker(self):
        ex = FakeExchange()
        self.reject_with(ex, 'INVALID_LIMIT_PRICE_POST_ONLY')
        md, engine = make(ex)
        r = engine.execute_trade(PID, D('100'), SPEC)
        self.assertFalse(r.success)
        self.assertIn('post-only rejections', r.error_message)
        self.assertEqual(len(ex.placed), engine.breakers.max_post_only_failures)

    def test_insufficient_funds_stops_immediately(self):
        ex = FakeExchange()
        self.reject_with(ex, 'INSUFFICIENT_FUND')
        md, engine = make(ex)
        r = engine.execute_trade(PID, D('100'), SPEC)
        self.assertIn('insufficient funds', r.error_message)
        self.assertEqual(len(ex.placed), 1)

    def test_remainder_below_minimum_stops_without_placing(self):
        ex = FakeExchange()
        md, engine = make(ex)
        r = engine.execute_trade(PID, D('0.50'), SPEC)
        self.assertIn('below exchange minimum', r.error_message)
        self.assertEqual(ex.placed, [])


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

    def test_bundled_spec_file_parses(self):
        import json
        from pathlib import Path
        data = json.loads(Path('data/coinbase_product_specs.json').read_text())
        for pid, raw in data.items():
            spec = ProductSpec.parse(pid, raw)
            self.assertGreater(spec.price_increment, 0)
            self.assertTrue(spec.accepts_new_orders)

    def test_spec_flags_block_trading(self):
        self.assertFalse(ProductSpec.parse(PID, dict(SPEC_FIELDS, cancel_only=True)).accepts_new_orders)
        self.assertFalse(ProductSpec.parse(PID, dict(SPEC_FIELDS, status='offline')).accepts_new_orders)
        with self.assertRaises(ValueError):
            ProductSpec.parse(PID, {'status': 'online'})

    def test_redaction(self):
        pem = "-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIabcdefghijklmnopqrstuvwxyz0123456789\n-----END EC PRIVATE KEY-----\n"
        register_secret(pem)
        self.assertNotIn('MHcCAQEE', redact(f"error with {pem}"))
        self.assertNotIn('MHcCAQEE', redact("partial MHcCAQEEIabcdefghijklmnopqrstuvwxyz0123456789"))
        self.assertNotIn('xyz123secret', redact("api_secret=xyz123secret"))
        self.assertNotIn('abc', redact("organizations/abc-1/apiKeys/def-2").replace('***', ''))


if __name__ == '__main__':
    unittest.main()
