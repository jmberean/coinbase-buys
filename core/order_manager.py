"""
Order placement, tracking and execution. Every order is post-only (maker).

Key invariants:
- Fill accounting is per order and cumulative (OrderStore). The total for a
  product is the sum of each of its orders' latest cumulative fill, so a fill
  can never be counted twice.
- After cancelling an order, its final fill is confirmed via REST before the
  remaining budget is computed, so fills racing the cancel are never lost.
- Every order carries a client_order_id prefixed with this run's ID. If a
  placement request gets no answer, the orders are searched for that
  client_order_id. If it isn't listed (the list can lag), the identical request
  is sent again: Coinbase never creates a second order for a client_order_id it
  already has, it returns the existing order. A job only moves on to a new
  client_order_id after a clear answer; without one it stops. Shutdown cancels
  every open order carrying the run prefix.
- Every order is good-til-date: Coinbase cancels it ORDER_EXPIRY_MARGIN after its
  product's time limit, so an order left open by a crash, a force-quit or a lost
  network can't fill hours later.
- A resting order is only cancelled/repriced when someone outbids it.
"""

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Optional

from core.exchange import Exchange, ExchangeError, OrderSnapshot, PlaceResult
from core.market_data import MarketDataProvider
from core.products import ProductCatalog
from models.types import (
    TERMINAL_STATUSES,
    CircuitBreakerConfig,
    OrderFill,
    ProductSpec,
    TradeResult,
    TradingConfig,
)
from strategies.limit_price import DEFAULT_STRATEGY, PricingStrategy
from utils.validators import validate_order_size

logger = logging.getLogger(__name__)

HUNDRED = Decimal('100')

# Seconds after a product's time limit at which Coinbase cancels its orders by itself
ORDER_EXPIRY_MARGIN = 60.0
# Sends of one order (same client_order_id) while Coinbase gives no clear answer
PLACE_ATTEMPTS = 3
RESEND_DELAY = 0.5


def _says_duplicate(error: Optional[str]) -> bool:
    """Coinbase reports a reused client_order_id as DUPLICATE_CLIENT_ORDER_ID."""
    return 'DUPLICATE' in (error or '').upper()


def size_for_quote(quote: Decimal, price: Decimal, size_increment: Decimal) -> Decimal:
    """Largest base size (multiple of size_increment) whose cost does not exceed quote."""
    return (quote / price / size_increment).to_integral_value(rounding=ROUND_DOWN) * size_increment


class OrderClient:
    """Order operations on top of an Exchange, with ambiguity handling and fill tracking."""

    def __init__(
        self,
        exchange: Exchange,
        market_data: MarketDataProvider,
        run_prefix: str,
    ):
        self.exchange = exchange
        self.market_data = market_data
        self.run_prefix = run_prefix

    def new_client_order_id(self) -> str:
        return f"{self.run_prefix}-{uuid.uuid4().hex[:20]}"

    def place_post_only_buy(
        self,
        product_id: str,
        base_size: Decimal,
        limit_price: Decimal,
        client_order_id: str,
        expires_at: datetime,
    ) -> PlaceResult:
        """
        Place one order. A request that gets no answer (timeout, dropped connection) may still
        have created it, so the client_order_id is looked up. If it isn't listed, the identical
        request is sent again, which can't buy twice: Coinbase returns the existing order for a
        client_order_id it already has. A rejection after a no-answer send is double-checked
        the same way. With no clear answer after PLACE_ATTEMPTS sends, the outcome is unknown.
        """
        in_doubt: Optional[str] = None   # a send got no answer: an order with this id may exist
        for attempt in range(PLACE_ATTEMPTS):
            if attempt:
                logger.info("    🔁 Re-sending the same order (its client_order_id can't create a second one)")
                time.sleep(RESEND_DELAY * attempt)
            result: Optional[PlaceResult] = None
            try:
                result = self.exchange.place_post_only_buy(
                    client_order_id, product_id, base_size, limit_price, expires_at)
            except ExchangeError as e:
                in_doubt = str(e)
                logger.warning(f"    ⚠️ Placement request errored ({e}); checking whether it landed")
            if result is not None:
                if result.success:
                    return result
                if in_doubt is None and not _says_duplicate(result.error):
                    return result   # a clear rejection: no order exists with this id

            checked, found = self._find(product_id, client_order_id)
            if found is not None:
                logger.info(f"    ✅ Order did land on the exchange: {found.order_id} ({found.status})")
                self.market_data.orders.update(found.order_id, found.status, found.filled_size, found.filled_value)
                return PlaceResult(order_id=found.order_id)
            if not checked:
                break
            if result is not None and not _says_duplicate(result.error):
                return result       # rejected, and the lookup confirms nothing landed earlier
            # No answer yet (or "duplicate" but not listed yet): send the identical request again
        return PlaceResult(order_id=None, outcome_unknown=True,
                           error=f"{in_doubt or 'duplicate client_order_id'}; "
                                 "could not confirm whether the order exists")

    def _find(self, product_id: str, client_order_id: str) -> tuple[bool, Optional[OrderSnapshot]]:
        """(checked, order) for a client_order_id; checked is False if Coinbase couldn't be asked."""
        for attempt in range(3):
            try:
                return True, self.exchange.find_order_by_client_id(product_id, client_order_id)
            except ExchangeError as e:
                logger.warning(f"    ⚠️ Lookup attempt {attempt + 1} failed: {e}")
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        return False, None

    def list_open_orders(self, product_ids: list[str]) -> Optional[list[OrderSnapshot]]:
        """Open orders for these products, or None if Coinbase couldn't be asked."""
        for attempt in range(3):
            try:
                return self.exchange.list_open_orders(product_ids)
            except ExchangeError as e:
                logger.warning(f"⚠️ Listing open orders failed (attempt {attempt + 1}): {e}")
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        return None

    def cancel(self, order_ids: list[str]) -> bool:
        order_ids = [o for o in order_ids if o]
        if not order_ids:
            return True
        try:
            self.exchange.cancel_orders(order_ids)
            return True
        except ExchangeError as e:
            logger.warning(f"⚠️ Cancel failed for {order_ids}: {e}")
            return False

    def cancel_and_settle(self, order_id: str, timeout: float = 5.0) -> bool:
        """Cancel an order and wait until its final fill is known. False if that can't be confirmed."""
        self.cancel([order_id])
        deadline = time.time() + timeout
        retried = False
        while time.time() < deadline:
            f = self.refresh_order(order_id)
            if f and f.status in TERMINAL_STATUSES:
                return True
            if not retried and time.time() > deadline - timeout / 2:
                self.cancel([order_id])  # the first cancel request may have been lost
                retried = True
            time.sleep(0.25)
        logger.warning(f"    ⚠️ Order {order_id} not confirmed closed after cancel")
        return False

    def refresh_order(self, order_id: str) -> Optional[OrderFill]:
        """Fetch an order via REST and merge it into the order store."""
        try:
            snap = self.exchange.get_order(order_id)
        except ExchangeError as e:
            logger.warning(f"⚠️ Order status check failed: {e}")
            snap = None
        if snap is None:
            return self.market_data.orders.get(order_id)
        return self.market_data.orders.update(order_id, snap.status, snap.filled_size, snap.filled_value)


class StopBuying(Exception):
    """Raised inside a BuyJob to end it; carries the human-readable reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class BuyJob:
    """
    Buys one product with post-only orders until the target is reached or a
    limit is hit. At most one order rests at a time.
    """

    def __init__(self, engine: "TradingEngine", product_id: str, target: Decimal, spec: ProductSpec):
        self.product_id = product_id
        self.target = target
        self.spec = spec
        self.config = engine.config
        self.breakers = engine.breakers
        self.stop_event = engine.stop_event
        self.pricing_strategy = engine.pricing_strategy
        self.market_data = engine.market_data
        self.orders = engine.orders

        self.start = 0.0
        self.expires_at: Optional[datetime] = None
        self.order_ids: list[str] = []
        self.current: Optional[str] = None
        self.current_price: Optional[Decimal] = None
        self.placed_at = 0.0
        self.last_rest_poll = 0.0
        self.attempts = 0
        self.reprices = 0
        self.post_only_failures = 0
        self.order_failures = 0

    # ------------------------------------------------------------------ driver

    def run(self) -> TradeResult:
        self.start = time.time()
        self.expires_at = datetime.fromtimestamp(
            self.start + self.config.max_chase_time + ORDER_EXPIRY_MARGIN, tz=timezone.utc)
        logger.info(f"⚡ {self.product_id}: buying ${self.target} (post-only; Coinbase cancels "
                    f"any order still open at {self.expires_at.astimezone():%H:%M:%S})")
        stop_reason: Optional[str] = None
        try:
            while not self._target_reached():
                self._check_limits()
                if self.current:
                    self._manage_resting_order()
                else:
                    self._place_next_order()
        except StopBuying as stop:
            stop_reason = stop.reason
        return self._finish(stop_reason)

    # ------------------------------------------------------------------ steps

    def _check_limits(self) -> None:
        if self.stop_event.is_set():
            raise StopBuying("shutdown requested")
        if time.time() - self.start >= self.config.max_chase_time:
            raise StopBuying(f"time limit ({self.config.max_chase_time:g}s)")

    def _manage_resting_order(self) -> None:
        """Watch the resting order: clear it when done, reprice it when outbid."""
        state = self._order_state(self.current)
        if state and state.status in TERMINAL_STATUSES:
            if state.status != 'FILLED':
                logger.warning(f"    ⚠️ Order {state.status}; re-placing remainder")
            self.current = None
            return

        bid, _, ok = self.market_data.get_market_data(self.product_id)
        outbid = ok and self.current_price is not None and bid > self.current_price
        if outbid and time.time() - self.placed_at >= self.config.min_reprice_interval:
            if self.reprices >= self.config.max_reprices:
                raise StopBuying(f"max reprices ({self.config.max_reprices})")
            logger.info(f"    🏃 Outbid ({self.current_price} < bid {bid}); repricing")
            if not self.orders.cancel_and_settle(self.current):
                # The old order might still be live; placing another could double-buy
                raise StopBuying("could not confirm the outbid order was cancelled")
            self.current = None
            self.reprices += 1
            return

        self.market_data.wait_for_update(self.product_id, self.config.loop_interval)

    def _place_next_order(self) -> None:
        """Place one post-only order for the remaining budget."""
        bid, ask, ok = self.market_data.get_market_data(self.product_id)
        if not ok:
            self.market_data.wait_for_update(self.product_id, 0.5)
            return

        priced = self.pricing_strategy.calculate(bid, ask, self.spec.price_increment)
        if not priced:
            raise StopBuying("no valid maker price")
        limit_price, strategy = priced

        remaining = self._remaining_quote()
        base_size = size_for_quote(remaining, limit_price, self.spec.base_increment)
        order_quote = base_size * limit_price
        valid, issues = validate_order_size(self.product_id, order_quote, base_size, self.spec)
        if not valid:
            raise StopBuying("remaining amount below exchange minimum: " + "; ".join(issues))

        self.attempts += 1
        logger.info(
            f"    ⚡ #{self.attempts} {self.product_id}: {base_size} @ {limit_price} "
            f"(${order_quote:.2f} of ${remaining:.2f} left) bid={bid} ask={ask} [{strategy}]"
        )
        result = self.orders.place_post_only_buy(
            self.product_id, base_size, limit_price, self.orders.new_client_order_id(), self.expires_at
        )
        if result.success:
            self._on_placed(result.order_id, limit_price)
        elif result.outcome_unknown:
            # Never risk a duplicate; exit cleanup cancels any run-tagged order still open
            raise StopBuying(f"placement outcome unknown ({result.error})")
        else:
            self._on_rejected(result.error or 'Unknown error')

    def _on_placed(self, order_id: str, limit_price: Decimal) -> None:
        self.current = order_id
        self.current_price = limit_price
        self.placed_at = time.time()
        self.order_ids.append(order_id)
        self.market_data.orders.update(order_id, None, None, None)
        self.post_only_failures = self.order_failures = 0

    def _on_rejected(self, err: str) -> None:
        if 'POST_ONLY' in err or 'post only' in err.lower():
            # Book moved between read and placement; retry with fresh data
            self.post_only_failures += 1
            if self.post_only_failures >= self.breakers.max_post_only_failures:
                raise StopBuying(f"{self.post_only_failures} consecutive post-only rejections")
            self.market_data.wait_for_update(self.product_id, 0.2)
            return

        logger.warning(f"    ❌ Order rejected: {err}")
        if 'INSUFFICIENT_FUND' in err:
            raise StopBuying("insufficient funds")
        self.order_failures += 1
        if self.order_failures >= self.breakers.max_order_failures:
            raise StopBuying(f"{self.order_failures} consecutive order failures")
        self.stop_event.wait(min(2 ** self.order_failures * 0.25, 5))

    def _finish(self, stop_reason: Optional[str]) -> TradeResult:
        """Cancel anything still resting, settle final fills, and report."""
        if self.current and not self.orders.cancel_and_settle(self.current):
            note = f"order {self.current} may still be open — check Coinbase"
            stop_reason = f"{stop_reason}; {note}" if stop_reason else note

        filled_size, filled_value = self._filled()
        completion = self._completion()
        success = completion >= self.config.completion_threshold_percentage
        elapsed = time.time() - self.start

        if success:
            logger.info(f"    🎯 {self.product_id} done: ${filled_value:.2f} ({completion:.1f}%) in {elapsed:.1f}s")
        else:
            logger.warning(
                f"    ⏰ {self.product_id} stopped ({stop_reason}): ${filled_value:.2f} ({completion:.1f}%)"
            )

        return TradeResult(
            product_id=self.product_id,
            success=success,
            quote_amount=self.target,
            filled_size=filled_size,
            filled_value=filled_value,
            execution_time=elapsed,
            attempts=self.attempts,
            completion_percentage=completion,
            error_message=None if success else f"{stop_reason}; {completion:.1f}% filled",
        )

    # ------------------------------------------------------------------ helpers

    def _order_state(self, order_id: str) -> Optional[OrderFill]:
        """Latest order state; polls REST if the WebSocket has been quiet on it."""
        state = self.market_data.orders.get(order_id)
        now = time.time()
        poll = self.config.order_poll_interval
        ws_quiet = state is None or now - state.updated_at > poll
        if ws_quiet and now - self.last_rest_poll > poll:
            self.last_rest_poll = now
            state = self.orders.refresh_order(order_id)
        return state

    def _filled(self) -> tuple[Decimal, Decimal]:
        size = value = Decimal('0')
        for oid in self.order_ids:
            f = self.market_data.orders.get(oid)
            if f:
                size += f.filled_size
                value += f.filled_value
        return size, value

    def _completion(self) -> Decimal:
        return self._filled()[1] / self.target * HUNDRED if self.target else Decimal('0')

    def _target_reached(self) -> bool:
        return self._completion() >= self.config.completion_threshold_percentage

    def _remaining_quote(self) -> Decimal:
        inc = self.spec.quote_increment
        return ((self.target - self._filled()[1]) / inc).to_integral_value(ROUND_DOWN) * inc


class TradingEngine:
    """Shared state for a run; creates one BuyJob per product."""

    def __init__(
        self,
        exchange: Exchange,
        market_data: MarketDataProvider,
        catalog: ProductCatalog,
        config: TradingConfig,
        circuit_breaker_config: CircuitBreakerConfig,
        stop_event: threading.Event,
        pricing_strategy: PricingStrategy = DEFAULT_STRATEGY,
    ):
        self.market_data = market_data
        self.catalog = catalog
        self.config = config
        self.breakers = circuit_breaker_config
        self.stop_event = stop_event
        self.pricing_strategy = pricing_strategy

        self.run_prefix = f"cbb-{uuid.uuid4().hex[:8]}"
        self.orders = OrderClient(exchange, market_data, self.run_prefix)

    def execute_trade(self, product_id: str, quote_amount: Decimal, spec: ProductSpec) -> TradeResult:
        return BuyJob(self, product_id, Decimal(quote_amount), spec).run()

    # ------------------------------------------------------------------ cleanup

    def cleanup_open_orders(self, product_ids: list[str]) -> None:
        """Cancel every open order this run created (identified by client_order_id prefix)."""
        open_orders = self.orders.list_open_orders(product_ids)
        if open_orders is None:
            logger.error(f"❌ Could not check Coinbase for open orders from this run. Any still open is "
                         f"cancelled by Coinbase {ORDER_EXPIRY_MARGIN:.0f}s after its coin's time limit")
            return
        mine = [o.order_id for o in open_orders
                if (o.client_order_id or '').startswith(self.run_prefix)]
        if not mine:
            return
        logger.info(f"🧹 Cancelling {len(mine)} open order(s) from this run...")
        for i in range(0, len(mine), 100):
            self.orders.cancel(mine[i:i + 100])
