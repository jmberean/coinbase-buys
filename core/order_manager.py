"""
Order placement, tracking and execution. Every order is post-only (maker).

Key invariants:
- Fill accounting is per order and cumulative (OrderStore). The total for a
  product is the sum of each of its orders' latest cumulative fill, so a fill
  can never be counted twice.
- After cancelling an order, its final fill is confirmed via REST before the
  remaining budget is computed, so fills racing the cancel are never lost.
- Every order carries a client_order_id prefixed with this run's ID. If a
  placement request errors out ambiguously, the open orders are searched for
  that client_order_id before anything else is placed (no orphaned duplicates),
  and shutdown cancels every open order carrying the run prefix.
- A resting order is only cancelled/repriced when someone outbids it.
"""

import logging
import threading
import time
import uuid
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
        dry_run: bool,
    ):
        self.exchange = exchange
        self.market_data = market_data
        self.run_prefix = run_prefix
        self.dry_run = dry_run

    def new_client_order_id(self) -> str:
        return f"{self.run_prefix}-{uuid.uuid4().hex[:20]}"

    def place_post_only_buy(
        self,
        product_id: str,
        base_size: Decimal,
        limit_price: Decimal,
        client_order_id: str,
    ) -> PlaceResult:
        if self.dry_run:
            order_id = f"dry-run-{uuid.uuid4()}"
            logger.info(f"    🧪 DRY RUN: post-only buy {base_size} @ {limit_price}")
            # Simulate an immediate full fill
            self.market_data.orders.update(order_id, 'FILLED', base_size, base_size * limit_price)
            return PlaceResult(order_id=order_id)

        try:
            return self.exchange.place_post_only_buy(client_order_id, product_id, base_size, limit_price)
        except ExchangeError as e:
            # Ambiguous: the order may or may not exist on the exchange
            logger.warning(f"    ⚠️ Placement request errored ({e}); checking whether it landed")
            existing = self.find_open_order_by_client_id(product_id, client_order_id)
            if existing:
                logger.info(f"    ✅ Order did land on the exchange: {existing}")
                return PlaceResult(order_id=existing)
            return PlaceResult(order_id=None, error=str(e))

    def find_open_order_by_client_id(self, product_id: str, client_order_id: str) -> Optional[str]:
        for order in self.list_open_orders([product_id]):
            if order.client_order_id == client_order_id:
                return order.order_id
        return None

    def list_open_orders(self, product_ids: list[str]) -> list[OrderSnapshot]:
        try:
            return self.exchange.list_open_orders(product_ids)
        except ExchangeError as e:
            logger.warning(f"⚠️ Listing open orders failed: {e}")
            return []

    def cancel(self, order_ids: list[str]) -> bool:
        order_ids = [o for o in order_ids if o and not o.startswith('dry-run-')]
        if not order_ids:
            return True
        try:
            self.exchange.cancel_orders(order_ids)
            return True
        except ExchangeError as e:
            logger.warning(f"⚠️ Cancel failed for {order_ids}: {e}")
            return False

    def refresh_order(self, order_id: str) -> Optional[OrderFill]:
        """Fetch an order via REST and merge it into the order store."""
        if order_id.startswith('dry-run-'):
            return self.market_data.orders.get(order_id)
        try:
            snap = self.exchange.get_order(order_id)
        except ExchangeError as e:
            logger.warning(f"⚠️ Order status check failed: {e}")
            snap = None
        if snap is None:
            return self.market_data.orders.get(order_id)
        return self.market_data.orders.update(order_id, snap.status, snap.filled_size, snap.filled_value)


class TradingEngine:
    """Executes post-only buys, one product per thread."""

    def __init__(
        self,
        exchange: Exchange,
        market_data: MarketDataProvider,
        catalog: ProductCatalog,
        config: TradingConfig,
        circuit_breaker_config: CircuitBreakerConfig,
        stop_event: threading.Event,
        pricing_strategy: PricingStrategy = DEFAULT_STRATEGY,
        dry_run: bool = False,
    ):
        self.market_data = market_data
        self.catalog = catalog
        self.config = config
        self.breakers = circuit_breaker_config
        self.stop_event = stop_event
        self.pricing_strategy = pricing_strategy
        self.dry_run = dry_run

        self.run_prefix = f"cbb-{uuid.uuid4().hex[:8]}"
        self.orders = OrderClient(exchange, market_data, self.run_prefix, dry_run)

    # ------------------------------------------------------------------ helpers

    def _filled(self, order_ids: list[str]) -> tuple[Decimal, Decimal]:
        size = value = Decimal('0')
        for oid in order_ids:
            f = self.market_data.orders.get(oid)
            if f:
                size += f.filled_size
                value += f.filled_value
        return size, value

    def _cancel_and_settle(self, order_id: str) -> None:
        """Cancel an order and wait until its final fill is known."""
        self.orders.cancel([order_id])
        deadline = time.time() + 5
        while time.time() < deadline:
            f = self.orders.refresh_order(order_id)
            if f and f.status in TERMINAL_STATUSES:
                return
            time.sleep(0.25)
        logger.warning(f"    ⚠️ Order {order_id} not confirmed terminal after cancel")

    # ------------------------------------------------------------------ main loop

    def execute_trade(self, product_id: str, quote_amount: Decimal, spec: ProductSpec) -> TradeResult:
        logger.info(f"⚡ {product_id}: buying ${quote_amount} (post-only)")
        start = time.time()
        target = Decimal(quote_amount)
        quote_inc = spec.quote_increment

        my_orders: list[str] = []
        current: Optional[str] = None
        current_price: Optional[Decimal] = None
        placed_at = 0.0
        last_rest_poll = 0.0
        attempts = reprices = 0
        post_only_failures = order_failures = 0
        stop_reason: Optional[str] = None

        def done_pct() -> Decimal:
            return self._filled(my_orders)[1] / target * HUNDRED

        while True:
            if self.stop_event.is_set():
                stop_reason = "shutdown requested"
                break
            if time.time() - start >= self.config.max_chase_time:
                stop_reason = f"time limit ({self.config.max_chase_time:g}s)"
                break
            if done_pct() >= self.config.completion_threshold_percentage:
                break

            # ---- manage the resting order
            if current:
                state = self.market_data.orders.get(current)
                now = time.time()
                if (state is None or now - state.updated_at > self.config.order_poll_interval) \
                        and now - last_rest_poll > self.config.order_poll_interval:
                    state = self.orders.refresh_order(current)
                    last_rest_poll = now

                if state and state.status in TERMINAL_STATUSES:
                    if state.status != 'FILLED':
                        logger.warning(f"    ⚠️ Order {state.status}; re-placing remainder")
                    current = None
                    continue

                bid, ask, ok = self.market_data.get_market_data(product_id)
                outbid = ok and current_price is not None and bid > current_price
                if outbid and now - placed_at >= self.config.min_reprice_interval:
                    if reprices >= self.config.max_reprices:
                        stop_reason = f"max reprices ({self.config.max_reprices})"
                        break
                    logger.info(f"    🏃 Outbid ({current_price} < bid {bid}); repricing")
                    self._cancel_and_settle(current)
                    current = None
                    reprices += 1
                    continue

                self.market_data.wait_for_update(product_id, self.config.loop_interval)
                continue

            # ---- no resting order: place one for the remaining budget
            bid, ask, ok = self.market_data.get_market_data(product_id)
            if not ok:
                self.market_data.wait_for_update(product_id, 0.5)
                continue

            priced = self.pricing_strategy.calculate(bid, ask, spec.price_increment)
            if not priced:
                stop_reason = "no valid maker price"
                break
            limit_price, strategy = priced

            _, filled_value = self._filled(my_orders)
            remaining = ((target - filled_value) / quote_inc).to_integral_value(ROUND_DOWN) * quote_inc
            base_size = size_for_quote(remaining, limit_price, spec.base_increment)
            order_quote = base_size * limit_price

            valid, issues = validate_order_size(product_id, order_quote, base_size, spec)
            if not valid:
                stop_reason = "remaining amount below exchange minimum: " + "; ".join(issues)
                break

            attempts += 1
            logger.info(
                f"    ⚡ #{attempts} {product_id}: {base_size} @ {limit_price} "
                f"(${order_quote:.2f} of ${remaining:.2f} left) bid={bid} ask={ask} [{strategy}]"
            )
            client_id = self.orders.new_client_order_id()
            result = self.orders.place_post_only_buy(product_id, base_size, limit_price, client_id)

            if result.success:
                current = result.order_id
                current_price = limit_price
                placed_at = time.time()
                my_orders.append(current)
                self.market_data.orders.update(current, None, None, None)
                post_only_failures = order_failures = 0
                continue

            err = result.error or 'Unknown error'
            if 'POST_ONLY' in err or 'post only' in err.lower():
                # Book moved between read and placement; just retry with fresh data
                post_only_failures += 1
                if post_only_failures >= self.breakers.max_post_only_failures:
                    stop_reason = f"{post_only_failures} consecutive post-only rejections"
                    break
                self.market_data.wait_for_update(product_id, 0.2)
                continue

            logger.warning(f"    ❌ Order rejected: {err}")
            if 'INSUFFICIENT_FUND' in err:
                stop_reason = "insufficient funds"
                break
            order_failures += 1
            if order_failures >= self.breakers.max_order_failures:
                stop_reason = f"{order_failures} consecutive order failures"
                break
            self.stop_event.wait(min(2 ** order_failures * 0.25, 5))

        # ---- wrap up: cancel anything still resting and settle final fills
        if current:
            self._cancel_and_settle(current)

        filled_size, filled_value = self._filled(my_orders)
        completion = filled_value / target * HUNDRED if target else Decimal('0')
        success = completion >= self.config.completion_threshold_percentage
        elapsed = time.time() - start

        if success:
            logger.info(f"    🎯 {product_id} done: ${filled_value:.2f} ({completion:.1f}%) in {elapsed:.1f}s")
        else:
            logger.warning(
                f"    ⏰ {product_id} stopped ({stop_reason}): ${filled_value:.2f} ({completion:.1f}%)"
            )

        return TradeResult(
            product_id=product_id,
            success=success,
            quote_amount=target,
            filled_size=filled_size,
            filled_value=filled_value,
            execution_time=elapsed,
            attempts=attempts,
            completion_percentage=completion,
            error_message=None if success else f"{stop_reason}; {completion:.1f}% filled",
        )

    # ------------------------------------------------------------------ cleanup

    def cleanup_open_orders(self, product_ids: list[str]) -> None:
        """Cancel every open order this run created (identified by client_order_id prefix)."""
        if self.dry_run:
            return
        open_orders = self.orders.list_open_orders(product_ids)
        mine = [o.order_id for o in open_orders
                if (o.client_order_id or '').startswith(self.run_prefix)]
        if not mine:
            return
        logger.info(f"🧹 Cancelling {len(mine)} open order(s) from this run...")
        for i in range(0, len(mine), 100):
            self.orders.cancel(mine[i:i + 100])
