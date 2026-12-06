"""
Exchange adapter: the only module that talks to the Coinbase REST SDK.

SDK responses are converted into the project's own types here, so the rest of
the code never touches raw SDK objects. Transport-level failures are raised as
ExchangeError with secrets already redacted.
"""

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, Protocol

from coinbase.rest import RESTClient

from models.types import ProductSpec
from utils.validators import sanitize_error_message, validate_market_data

logger = logging.getLogger(__name__)


class ExchangeError(Exception):
    """A request failed or its outcome is unknown (message is already sanitized)."""


@dataclass(frozen=True)
class OrderSnapshot:
    order_id: str
    client_order_id: Optional[str]
    status: Optional[str]
    filled_size: Decimal
    filled_value: Decimal


@dataclass(frozen=True)
class PlaceResult:
    """Outcome of a placement the exchange answered (accepted or rejected)."""
    order_id: Optional[str]
    error: Optional[str] = None
    outcome_unknown: bool = False  # the order may exist on the exchange; do not re-place

    @property
    def success(self) -> bool:
        return self.order_id is not None


class Exchange(Protocol):
    def get_product_spec(self, product_id: str) -> ProductSpec: ...
    def usd_available(self) -> Decimal: ...
    def maker_fee_rate(self) -> Decimal: ...
    def best_bid_ask(self, product_id: str) -> Optional[tuple[Decimal, Decimal]]: ...
    def place_post_only_buy(self, client_order_id: str, product_id: str, base_size: Decimal,
                            limit_price: Decimal, expires_at: datetime) -> PlaceResult: ...
    def get_order(self, order_id: str) -> Optional[OrderSnapshot]: ...
    def list_open_orders(self, product_ids: list[str]) -> list[OrderSnapshot]: ...
    def find_order_by_client_id(self, product_id: str, client_order_id: str) -> Optional[OrderSnapshot]: ...
    def cancel_orders(self, order_ids: list[str]) -> None: ...


class RateLimiter:
    """Thread-safe minimum spacing between requests."""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._next_allowed - now
            self._next_allowed = max(now, self._next_allowed) + self.min_interval
        if delay > 0:
            time.sleep(delay)


def _field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _dec(value) -> Decimal:
    return Decimal(str(value)) if value not in (None, '') else Decimal('0')


def rfc3339(moment: datetime) -> str:
    """UTC timestamp in the form Coinbase expects for end_time, e.g. 2026-12-05T15:30:00Z."""
    if moment.tzinfo is None:
        raise ValueError("expiry time must be timezone-aware")
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _snapshot(o) -> OrderSnapshot:
    return OrderSnapshot(
        order_id=_field(o, 'order_id'),
        client_order_id=_field(o, 'client_order_id'),
        status=_field(o, 'status'),
        filled_size=_dec(_field(o, 'filled_size')),
        filled_value=_dec(_field(o, 'filled_value')),
    )


class CoinbaseExchange:
    """Exchange implementation backed by coinbase.rest.RESTClient."""

    def __init__(self, rest_client: RESTClient, min_api_interval: float = 0.05):
        self.rest = rest_client
        self.rate_limiter = RateLimiter(min_api_interval)

    def _call(self, fn, *args, **kwargs):
        self.rate_limiter.wait()
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            raise ExchangeError(sanitize_error_message(e)) from None

    def get_product_spec(self, product_id: str) -> ProductSpec:
        return ProductSpec.parse(product_id, self._call(self.rest.get_product, product_id))

    def usd_available(self) -> Decimal:
        total, found, cursor = Decimal('0'), False, None
        while True:
            resp = self._call(self.rest.get_accounts, limit=250, cursor=cursor)
            for account in _field(resp, 'accounts') or []:
                if _field(account, 'currency') == 'USD':
                    total += _dec(_field(_field(account, 'available_balance'), 'value'))
                    found = True
            cursor = _field(resp, 'cursor')
            if not _field(resp, 'has_next', False) or not cursor:
                break
        if not found:
            raise ExchangeError("No USD account found")
        return total

    def maker_fee_rate(self) -> Decimal:
        """Account's current maker fee as a fraction (e.g. 0.004 = 0.40%)."""
        resp = self._call(self.rest.get_transaction_summary)
        rate = _field(_field(resp, 'fee_tier') or {}, 'maker_fee_rate')
        if rate in (None, ''):
            raise ExchangeError("Fee tier not available")
        return Decimal(str(rate))

    def best_bid_ask(self, product_id: str) -> Optional[tuple[Decimal, Decimal]]:
        resp = self._call(self.rest.get_best_bid_ask, product_ids=[product_id])
        for pb in _field(resp, 'pricebooks') or []:
            pb = pb.to_dict() if hasattr(pb, 'to_dict') else pb
            if pb.get('product_id') != product_id or not pb.get('bids') or not pb.get('asks'):
                continue
            bid = Decimal(str(pb['bids'][0]['price']))
            ask = Decimal(str(pb['asks'][0]['price']))
            if validate_market_data(bid, ask)[0]:
                return bid, ask
        return None

    def place_post_only_buy(self, client_order_id: str, product_id: str, base_size: Decimal,
                            limit_price: Decimal, expires_at: datetime) -> PlaceResult:
        """
        Post-only, good-til-date limit buy: Coinbase cancels it at expires_at even if this
        process has died. Raises ExchangeError when the outcome is unknown (e.g. timeout).
        """
        resp = self._call(
            self.rest.limit_order_gtd_buy,
            client_order_id=client_order_id,
            product_id=product_id,
            base_size=str(base_size),
            limit_price=str(limit_price),
            end_time=rfc3339(expires_at),
            post_only=True,
        )
        if _field(resp, 'success', False):
            order_id = _field(_field(resp, 'success_response') or {}, 'order_id') or _field(resp, 'order_id')
            if order_id:
                return PlaceResult(order_id=order_id)
        err = _field(resp, 'error_response') or _field(resp, 'failure_reason') or 'Unknown error'
        return PlaceResult(order_id=None, error=sanitize_error_message(err))

    def get_order(self, order_id: str) -> Optional[OrderSnapshot]:
        order = _field(self._call(self.rest.get_order, order_id=order_id), 'order')
        return _snapshot(order) if order is not None else None

    def list_open_orders(self, product_ids: list[str]) -> list[OrderSnapshot]:
        orders: list[OrderSnapshot] = []
        cursor = None
        while True:
            resp = self._call(self.rest.list_orders, product_ids=product_ids,
                              order_status=["OPEN"], limit=250, cursor=cursor)
            orders.extend(_snapshot(o) for o in _field(resp, 'orders') or [])
            cursor = _field(resp, 'cursor')
            if not _field(resp, 'has_next', False) or not cursor:
                return orders

    def find_order_by_client_id(self, product_id: str, client_order_id: str) -> Optional[OrderSnapshot]:
        """Search recent orders in ANY status (an order can fill instantly). Raises if it can't check."""
        resp = self._call(self.rest.list_orders, product_ids=[product_id], limit=100)
        for o in _field(resp, 'orders') or []:
            if _field(o, 'client_order_id') == client_order_id:
                return _snapshot(o)
        return None

    def cancel_orders(self, order_ids: list[str]) -> None:
        if order_ids:
            self._call(self.rest.cancel_orders, order_ids=order_ids)


class SimulatedExchange:
    """
    Dry-run exchange: reads (specs, balance, prices) go to the real exchange;
    orders are never sent - each one is recorded as immediately filled.
    """

    def __init__(self, real: Exchange):
        self.real = real
        self._orders: dict[str, OrderSnapshot] = {}
        self._lock = threading.Lock()

    def get_product_spec(self, product_id: str) -> ProductSpec:
        return self.real.get_product_spec(product_id)

    def usd_available(self) -> Decimal:
        return self.real.usd_available()

    def maker_fee_rate(self) -> Decimal:
        return self.real.maker_fee_rate()

    def best_bid_ask(self, product_id: str) -> Optional[tuple[Decimal, Decimal]]:
        return self.real.best_bid_ask(product_id)

    def place_post_only_buy(self, client_order_id: str, product_id: str, base_size: Decimal,
                            limit_price: Decimal, expires_at: datetime) -> PlaceResult:
        rfc3339(expires_at)  # same validation as a real order
        order_id = f"dry-run-{uuid.uuid4()}"
        logger.info(f"    🧪 DRY RUN: post-only buy {product_id} {base_size} @ {limit_price}")
        with self._lock:
            self._orders[order_id] = OrderSnapshot(
                order_id, client_order_id, 'FILLED', base_size, base_size * limit_price)
        return PlaceResult(order_id=order_id)

    def get_order(self, order_id: str) -> Optional[OrderSnapshot]:
        with self._lock:
            return self._orders.get(order_id)

    def list_open_orders(self, product_ids: list[str]) -> list[OrderSnapshot]:
        return []  # simulated orders fill immediately

    def find_order_by_client_id(self, product_id: str, client_order_id: str) -> Optional[OrderSnapshot]:
        with self._lock:
            return next((o for o in self._orders.values() if o.client_order_id == client_order_id), None)

    def cancel_orders(self, order_ids: list[str]) -> None:
        return None
