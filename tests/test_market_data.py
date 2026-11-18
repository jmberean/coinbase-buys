"""WebSocket message parsing, order-store merging and REST fallback."""

import json
import time
import unittest
from decimal import Decimal as D

from core.exchange import CoinbaseExchange
from core.market_data import MarketDataProvider, OrderStore
from models.types import WebSocketConfig
from tests.fakes import FakeRestClient

PID = 'ETH-USD'

# Message shapes follow the Coinbase Advanced Trade WebSocket docs
L2_SNAPSHOT = {
    "channel": "l2_data", "client_id": "", "timestamp": "2026-11-18T12:00:00Z", "sequence_num": 0,
    "events": [{"type": "snapshot", "product_id": PID, "updates": [
        {"side": "bid", "event_time": "", "price_level": "100.00", "new_quantity": "2"},
        {"side": "bid", "event_time": "", "price_level": "99.90", "new_quantity": "5"},
        {"side": "offer", "event_time": "", "price_level": "100.10", "new_quantity": "1"},
        {"side": "offer", "event_time": "", "price_level": "100.20", "new_quantity": "3"},
    ]}],
}
L2_UPDATE = {
    "channel": "l2_data", "client_id": "", "timestamp": "", "sequence_num": 1,
    "events": [{"type": "update", "product_id": PID, "updates": [
        {"side": "bid", "event_time": "", "price_level": "100.00", "new_quantity": "0"},
        {"side": "offer", "event_time": "", "price_level": "100.05", "new_quantity": "4"},
    ]}],
}
USER_UPDATE = {
    "channel": "user", "client_id": "", "timestamp": "", "sequence_num": 2,
    "events": [{"type": "update", "orders": [{
        "order_id": "abc", "client_order_id": "cbb-x", "product_id": PID,
        "cumulative_quantity": "0.5", "leaves_quantity": "0.5", "avg_price": "100.00",
        "status": "OPEN", "order_side": "BUY", "order_type": "Limit",
    }]}],
}


def provider(rest=None, freshness=60):
    return MarketDataProvider(CoinbaseExchange(rest or FakeRestClient(), 0), 'k' * 20, 's' * 20, [PID],
                              WebSocketConfig(5, freshness, 15))


class WebSocketParsingTests(unittest.TestCase):

    def test_l2_snapshot_and_update_maintain_top_of_book(self):
        md = provider()
        md._on_message(json.dumps(L2_SNAPSHOT))
        self.assertEqual(md.get_market_data(PID), (D('100.00'), D('100.10'), True))
        md._on_message(json.dumps(L2_UPDATE))
        self.assertEqual(md.get_market_data(PID), (D('99.90'), D('100.05'), True))

    def test_user_update_without_filled_value_uses_avg_price(self):
        md = provider()
        md._on_message(json.dumps(USER_UPDATE))
        f = md.orders.get('abc')
        self.assertEqual((f.status, f.filled_size, f.filled_value), ('OPEN', D('0.5'), D('50.0000')))

    def test_sequence_gap_requests_reconnect(self):
        md = provider()
        md._on_message(json.dumps(L2_SNAPSHOT))
        self.assertFalse(md._reconnect_requested.is_set())
        gap = dict(L2_UPDATE, sequence_num=5)
        md._on_message(json.dumps(gap))
        self.assertTrue(md._reconnect_requested.is_set())

    def test_messages_for_other_products_are_ignored(self):
        md = provider()
        other = json.loads(json.dumps(L2_SNAPSHOT))
        other['events'][0]['product_id'] = 'BTC-USD'
        md._on_message(json.dumps(other))
        self.assertNotIn('BTC-USD', md._books)

    def test_malformed_message_does_not_raise(self):
        md = provider()
        md._on_message("not json")
        md._on_message(json.dumps({"channel": "l2_data", "events": [{"product_id": PID, "updates": [{}]}]}))

    def test_stale_book_falls_back_to_rest(self):
        rest = FakeRestClient(books={PID: ('50.00', '50.01')})
        md = provider(rest, freshness=0.01)
        md._on_message(json.dumps(L2_SNAPSHOT))
        time.sleep(0.02)
        self.assertEqual(md.get_market_data(PID), (D('50.00'), D('50.01'), True))

    def test_crossed_book_is_rejected(self):
        rest = FakeRestClient(books={PID: ('100.10', '100.00')})
        md = provider(rest)
        self.assertEqual(md.get_market_data(PID), (None, None, False))


class OrderStoreTests(unittest.TestCase):

    def test_fills_never_go_backwards(self):
        s = OrderStore()
        s.update('o', 'OPEN', D('2'), D('200'))
        s.update('o', 'OPEN', D('1'), D('100'))  # stale/out-of-order message
        self.assertEqual(s.get('o').filled_size, D('2'))
        self.assertEqual(s.get('o').filled_value, D('200'))

    def test_terminal_status_is_sticky(self):
        s = OrderStore()
        s.update('o', 'CANCELLED', D('1'), D('100'))
        s.update('o', 'OPEN', None, None)
        self.assertEqual(s.get('o').status, 'CANCELLED')

    def test_none_values_do_not_overwrite(self):
        s = OrderStore()
        s.update('o', 'OPEN', D('1'), D('100'))
        s.update('o', None, None, None)
        f = s.get('o')
        self.assertEqual((f.status, f.filled_size), ('OPEN', D('1')))


if __name__ == '__main__':
    unittest.main()
