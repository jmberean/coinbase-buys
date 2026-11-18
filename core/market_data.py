"""
Real-time market and order data over the Coinbase Advanced Trade WebSocket.

Channels:
- level2:     full order book per product -> accurate best bid/ask at all times
              (the ticker channel only updates on trades, so it goes stale)
- user:       our own order updates -> instant fill detection, no polling
- heartbeats: keeps the connection alive and lets the watchdog detect a dead feed

A watchdog thread reconnects when no message has arrived for
`stale_reconnect_timeout` seconds, when a sequence gap is detected, or when the
SDK gives up retrying.
"""

import json
import logging
import threading
import time
from collections import defaultdict
from decimal import Decimal
from typing import Optional, Tuple

from coinbase.rest import RESTClient
from coinbase.websocket import WSClient

from models.types import TERMINAL_STATUSES, OrderFill, WebSocketConfig
from utils.validators import sanitize_error_message, validate_market_data

logger = logging.getLogger(__name__)


class OrderStore:
    """
    Thread-safe store of the latest *cumulative* fill state per order.

    Both WebSocket updates and REST polls are merged here. Because values are
    cumulative and merged monotonically, the same fill can never be counted
    twice no matter how many times an order is checked.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._orders: dict[str, OrderFill] = {}

    def update(
        self,
        order_id: str,
        status: Optional[str],
        filled_size: Optional[Decimal],
        filled_value: Optional[Decimal],
    ) -> OrderFill:
        with self._lock:
            cur = self._orders.setdefault(order_id, OrderFill())
            if filled_size is not None and filled_size >= cur.filled_size:
                cur.filled_size = filled_size
                if filled_value is not None:
                    cur.filled_value = max(cur.filled_value, filled_value)
            if status:
                # Never move a terminal order back to a non-terminal status
                if cur.status not in TERMINAL_STATUSES or status in TERMINAL_STATUSES:
                    cur.status = status
            cur.updated_at = time.time()
            return OrderFill(cur.status, cur.filled_size, cur.filled_value, cur.updated_at)

    def get(self, order_id: str) -> Optional[OrderFill]:
        with self._lock:
            cur = self._orders.get(order_id)
            if cur is None:
                return None
            return OrderFill(cur.status, cur.filled_size, cur.filled_value, cur.updated_at)


class MarketDataProvider:
    """Order books + order updates over WebSocket with REST fallback."""

    def __init__(
        self,
        rest_client: RESTClient,
        api_key: str,
        api_secret: str,
        products: list[str],
        config: WebSocketConfig,
    ):
        self.rest_client = rest_client
        self.api_key = api_key
        self.api_secret = api_secret
        self.products = list(products)
        self._product_set = set(products)
        self.config = config

        # Order books: product -> {'bid': {price: qty}, 'offer': {price: qty}}
        self._books: dict[str, dict[str, dict[Decimal, Decimal]]] = {}
        self._book_time: dict[str, float] = {}
        self._lock = threading.Lock()

        self.orders = OrderStore()

        # Per-product wakeup events: set whenever book or order data changes
        self._events: dict[str, threading.Event] = defaultdict(threading.Event)

        self.ws_client: Optional[WSClient] = None
        self.stop_event = threading.Event()
        self._reconnect_requested = threading.Event()
        self._watchdog: Optional[threading.Thread] = None
        self._last_message = 0.0
        self._last_sequence: Optional[int] = None

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self.stop_event.clear()
        self._connect()
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="ws-watchdog", daemon=True)
        self._watchdog.start()

    def stop(self) -> None:
        if self.stop_event.is_set():
            return
        logger.info("⏹️ Stopping WebSocket connection...")
        self.stop_event.set()
        self._close_client()
        if self._watchdog and self._watchdog.is_alive():
            self._watchdog.join(timeout=5)
        logger.info("✅ WebSocket stopped")

    def _connect(self) -> None:
        logger.info("🔌 Connecting to WebSocket...")
        with self._lock:
            self._books.clear()
            self._book_time.clear()
        self._last_sequence = None
        self._last_message = time.time()

        client = WSClient(
            api_key=self.api_key,
            api_secret=self.api_secret,
            on_message=self._on_message,
            retry=True,
        )
        client.open()
        client.subscribe(product_ids=self.products, channels=["level2", "user"])
        client.subscribe(product_ids=[], channels=["heartbeats"])
        self.ws_client = client
        logger.info(f"📡 Subscribed to level2 + user + heartbeats for {len(self.products)} products")

    def _close_client(self) -> None:
        client, self.ws_client = self.ws_client, None
        if client:
            try:
                client.close()
            except Exception as e:
                logger.debug(f"WebSocket close error: {sanitize_error_message(e)}")

    def _watchdog_loop(self) -> None:
        backoff = 1.0
        while not self.stop_event.wait(1.0):
            client = self.ws_client
            silent_for = time.time() - self._last_message
            reason = None
            if self._reconnect_requested.is_set():
                reason = "sequence gap"
            elif client is None:
                reason = "no client"
            elif getattr(client, '_background_exception', None) is not None:
                reason = "SDK reported a connection failure"
            elif silent_for > self.config.stale_reconnect_timeout:
                reason = f"no messages for {silent_for:.0f}s"

            if reason is None:
                backoff = 1.0
                continue

            logger.warning(f"🔄 Reconnecting WebSocket ({reason})")
            self._reconnect_requested.clear()
            self._close_client()
            try:
                self._connect()
                backoff = 1.0
            except Exception as e:
                logger.error(f"❌ WebSocket reconnect failed: {sanitize_error_message(e)}")
                if self.stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, 30.0)

    # ------------------------------------------------------------------ messages

    def _on_message(self, msg) -> None:
        try:
            if isinstance(msg, (str, bytes)):
                msg = json.loads(msg)
            self._last_message = time.time()

            seq = msg.get('sequence_num')
            if isinstance(seq, int):
                if self._last_sequence is not None and seq != self._last_sequence + 1:
                    logger.warning(
                        f"⚠️ WebSocket sequence gap ({self._last_sequence} → {seq}); resyncing"
                    )
                    self._reconnect_requested.set()
                self._last_sequence = seq

            channel = msg.get('channel')
            if channel == 'l2_data':
                self._process_l2(msg)
            elif channel == 'user':
                self._process_user(msg)
            elif channel == 'subscriptions':
                logger.debug(f"Subscriptions: {msg.get('events')}")
        except Exception as e:
            logger.debug(f"⚠️ WebSocket message error: {sanitize_error_message(e)}")

    def _process_l2(self, msg: dict) -> None:
        now = time.time()
        touched = set()
        with self._lock:
            for event in msg.get('events', []):
                product_id = event.get('product_id')
                if product_id not in self._product_set:
                    continue
                if event.get('type') == 'snapshot' or product_id not in self._books:
                    self._books[product_id] = {'bid': {}, 'offer': {}}
                book = self._books[product_id]
                for u in event.get('updates', []):
                    side = u.get('side')
                    if side not in book:
                        continue
                    price = Decimal(u['price_level'])
                    qty = Decimal(u['new_quantity'])
                    if qty == 0:
                        book[side].pop(price, None)
                    else:
                        book[side][price] = qty
                self._book_time[product_id] = now
                touched.add(product_id)
        for product_id in touched:
            self._events[product_id].set()

    def _process_user(self, msg: dict) -> None:
        for event in msg.get('events', []):
            for o in event.get('orders', []) or []:
                order_id = o.get('order_id')
                if not order_id:
                    continue
                size = _dec(o.get('cumulative_quantity'))
                value = _dec(o.get('filled_value'))
                if value is None and size is not None:
                    avg = _dec(o.get('avg_price'))
                    value = size * avg if avg is not None else None
                self.orders.update(order_id, o.get('status'), size, value)
                product_id = o.get('product_id')
                if product_id:
                    self._events[product_id].set()

    # ------------------------------------------------------------------ queries

    def wait_for_update(self, product_id: str, timeout: float) -> None:
        """Block until new data for product_id arrives (or timeout)."""
        ev = self._events[product_id]
        ev.wait(timeout)
        ev.clear()

    def get_market_data(self, product_id: str) -> Tuple[Optional[Decimal], Optional[Decimal], bool]:
        """Best bid/ask from the live book, falling back to REST if stale."""
        with self._lock:
            book = self._books.get(product_id)
            age = time.time() - self._book_time.get(product_id, 0)
            if book and book['bid'] and book['offer'] and age < self.config.data_freshness_timeout:
                bid, ask = max(book['bid']), min(book['offer'])
                if validate_market_data(bid, ask)[0]:
                    return bid, ask, True
        return self._get_rest_market_data(product_id)

    def _get_rest_market_data(self, product_id: str) -> Tuple[Optional[Decimal], Optional[Decimal], bool]:
        try:
            response = self.rest_client.get_best_bid_ask(product_ids=[product_id])
            for pb in getattr(response, 'pricebooks', None) or []:
                pb = pb.to_dict() if hasattr(pb, 'to_dict') else pb
                if pb.get('product_id') != product_id or not pb.get('bids') or not pb.get('asks'):
                    continue
                bid = Decimal(str(pb['bids'][0]['price']))
                ask = Decimal(str(pb['asks'][0]['price']))
                if validate_market_data(bid, ask)[0]:
                    return bid, ask, True
        except Exception as e:
            logger.warning(f"⚠️ REST market data failed for {product_id}: {sanitize_error_message(e)}")
        return None, None, False

    def wait_for_data(self, timeout: float) -> bool:
        """Wait until every product has a populated book."""
        deadline = time.time() + timeout
        while time.time() < deadline and not self.stop_event.is_set():
            with self._lock:
                ready = [p for p in self.products if self._books.get(p, {}).get('bid')]
            if len(ready) == len(self.products):
                logger.info(f"✅ Order books ready for {len(ready)} products")
                return True
            time.sleep(0.1)
        logger.warning("⚠️ Not all order books ready; REST fallback will be used where needed")
        return False


def _dec(value) -> Optional[Decimal]:
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None
