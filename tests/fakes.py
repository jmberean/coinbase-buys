"""Shared test doubles: a fake Coinbase RESTClient (no network)."""

import threading
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

SPEC_FIELDS = {
    'status': 'online',
    'base_min_size': '0.00000001', 'base_max_size': '1000',
    'quote_min_size': '1', 'quote_max_size': '1000000',
    'base_increment': '0.00000001', 'quote_increment': '0.01', 'price_increment': '0.01',
}


class FakeRestClient:
    """Minimal stand-in for coinbase.rest.RESTClient, shaped like its responses."""

    def __init__(self, auto_fill=False, usd='1000', books=None, maker_fee='0.004'):
        self.orders = {}
        self.placed = []                 # order ids actually created
        self.sends = []                  # client_order_id of every placement request received
        self.cancelled = []
        self.fail_next_place_after_landing = False   # order is created, then the reply is lost
        self.fail_next_place_before_landing = False  # request is lost before any order exists
        self.new_orders_unlisted_for = 0  # list_orders calls that miss a new order (list lag)
        self.duplicate_reply = 'existing'  # reused client_order_id: 'existing' order or 'error'
        self.auto_fill = auto_fill
        self.usd = usd
        self.maker_fee = maker_fee
        self.books = books or {}
        self.lock = threading.Lock()
        self.n = 0

    # ---- orders
    def limit_order_gtd_buy(self, client_order_id, product_id, base_size, limit_price, end_time, post_only):
        assert post_only is True, "every order must be post-only"
        expiry = datetime.strptime(end_time, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        assert expiry > datetime.now(timezone.utc), "end_time must be in the future"
        with self.lock:
            self.sends.append(client_order_id)
            if self.fail_next_place_before_landing:
                self.fail_next_place_before_landing = False
                raise ConnectionError("connection reset")
            existing = next((o for o in self.orders.values() if o['client_order_id'] == client_order_id), None)
            if existing:
                # Coinbase never creates a second order for a client_order_id it already has
                if self.duplicate_reply == 'error':
                    return SimpleNamespace(success=False, error_response={
                        'error': 'UNKNOWN_FAILURE_REASON', 'new_order_failure_reason': 'DUPLICATE_CLIENT_ORDER_ID'})
                return SimpleNamespace(success=True, success_response={'order_id': existing['order_id']})
            self.n += 1
            oid = f"o{self.n}"
            self.orders[oid] = dict(order_id=oid, client_order_id=client_order_id, product_id=product_id,
                                    size=D(base_size), price=D(limit_price), status='OPEN',
                                    filled_size=D(0), filled_value=D(0), end_time=expiry,
                                    unlisted_for=self.new_orders_unlisted_for)
            self.placed.append(oid)
            if self.auto_fill:
                self.fill(oid, 1)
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
            order_id=order_id, client_order_id=o['client_order_id'],
            status=o['status'], filled_size=str(o['filled_size']), filled_value=str(o['filled_value'])))

    def cancel_orders(self, order_ids):
        for oid in order_ids:
            self.cancelled.append(oid)
            if self.orders[oid]['status'] == 'OPEN':
                self.orders[oid]['status'] = 'CANCELLED'
        return SimpleNamespace(results=[])

    def list_orders(self, product_ids, order_status=None, limit=None, cursor=None):
        orders = []
        for o in list(self.orders.values()):
            if (order_status and o['status'] not in order_status) or o['product_id'] not in product_ids:
                continue
            if o.get('unlisted_for', 0) > 0:     # the list lags behind a just-created order
                o['unlisted_for'] -= 1
                continue
            orders.append(SimpleNamespace(order_id=o['order_id'], client_order_id=o['client_order_id'],
                                          status=o['status'], filled_size=str(o['filled_size']),
                                          filled_value=str(o['filled_value'])))
        return SimpleNamespace(orders=orders, has_next=False, cursor=None)

    # ---- account / market
    def get_accounts(self, limit=None, cursor=None):
        return SimpleNamespace(
            accounts=[SimpleNamespace(currency='BTC', available_balance={'value': '1'}),
                      SimpleNamespace(currency='USD', available_balance={'value': self.usd})],
            has_next=False, cursor=None)

    def get_transaction_summary(self):
        return SimpleNamespace(fee_tier={'maker_fee_rate': self.maker_fee, 'taker_fee_rate': '0.006'})

    def get_product(self, product_id):
        return SimpleNamespace(product_id=product_id, trading_disabled=False, is_disabled=False,
                               cancel_only=False, **SPEC_FIELDS)

    def get_best_bid_ask(self, product_ids):
        pid = product_ids[0]
        bid, ask = self.books.get(pid, ('100.00', '100.10'))
        return SimpleNamespace(pricebooks=[{'product_id': pid, 'bids': [{'price': bid, 'size': '1'}],
                                            'asks': [{'price': ask, 'size': '1'}]}])
