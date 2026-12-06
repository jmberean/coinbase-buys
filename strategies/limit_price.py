"""
Limit price calculation for post-only (maker) buy orders.

Every price returned is strictly below the best ask (so the order rests on
the book and pays maker fees) and is a multiple of the product's price
increment.
"""

from abc import ABC, abstractmethod
from decimal import ROUND_DOWN, Decimal
from typing import Optional, Tuple

from models.types import PricingStrategy as PricingStrategyType


def floor_to_increment(value: Decimal, increment: Decimal) -> Decimal:
    """Round value down to a multiple of increment."""
    return (value / increment).to_integral_value(rounding=ROUND_DOWN) * increment


class PricingStrategy(ABC):
    """Abstract base class for pricing strategies."""

    @abstractmethod
    def calculate(
        self, best_bid: Decimal, best_ask: Decimal, price_increment: Decimal
    ) -> Optional[Tuple[Decimal, PricingStrategyType]]:
        """Return (limit_price, strategy_name), or None if no valid maker price exists."""


class TopOfBookStrategy(PricingStrategy):
    """
    Most aggressive price that is still post-only: one tick below the ask.

    - Spread of one tick: join the best bid (ask - 1 tick == bid).
    - Wider spread: ask - 1 tick, making us the best bid by a wide margin so
      the next seller hits us first.
    """

    def calculate(
        self, best_bid: Decimal, best_ask: Decimal, price_increment: Decimal
    ) -> Optional[Tuple[Decimal, PricingStrategyType]]:
        # Snap the ask down to the grid first, then step one tick below it
        limit_price = floor_to_increment(best_ask, price_increment)
        if limit_price >= best_ask:
            limit_price -= price_increment

        if limit_price <= 0:
            return None

        strategy: PricingStrategyType = "join-bid" if limit_price <= best_bid else "below-ask"
        return limit_price, strategy


DEFAULT_STRATEGY = TopOfBookStrategy()
