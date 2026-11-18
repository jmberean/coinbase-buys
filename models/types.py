"""
Type definitions for the trading bot.

All money / size values are Decimal end-to-end to avoid float rounding.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Optional, TypedDict

# Terminal order states on Coinbase Advanced Trade
TERMINAL_STATUSES = frozenset({'FILLED', 'CANCELLED', 'EXPIRED', 'FAILED'})

OrderStatus = Literal[
    'PENDING', 'OPEN', 'FILLED', 'CANCELLED', 'CANCEL_QUEUED',
    'EXPIRED', 'FAILED', 'UNKNOWN',
]
PricingStrategy = Literal['join-bid', 'below-ask']


class PrecisionData(TypedDict):
    """Increments used to round orders for a trading pair."""
    price_increment: Decimal
    size_increment: Decimal


class ProductSpec(TypedDict):
    """Product specification (loaded live from Coinbase, JSON file as fallback)."""
    product_id: str
    status: str
    base_min_size: str
    base_max_size: str
    quote_min_size: str
    quote_max_size: str
    base_increment: str
    quote_increment: str
    price_increment: str


class OrderResult(TypedDict):
    """Result of an order placement attempt."""
    success: bool
    order_id: Optional[str]
    client_order_id: Optional[str]
    error_message: Optional[str]


@dataclass
class OrderFill:
    """Latest known cumulative state of one order (cumulative, never a delta)."""
    status: str = 'UNKNOWN'
    filled_size: Decimal = Decimal('0')
    filled_value: Decimal = Decimal('0')
    updated_at: float = 0.0


@dataclass
class TradingConfig:
    """Trading configuration parameters."""
    max_chase_time: float
    max_reprices: int
    min_api_interval: float
    loop_interval: float
    min_reprice_interval: float
    order_poll_interval: float
    completion_threshold_percentage: Decimal
    max_concurrent_products: int


@dataclass
class CircuitBreakerConfig:
    """Circuit breaker configuration."""
    max_post_only_failures: int
    max_order_failures: int


@dataclass
class WebSocketConfig:
    """WebSocket configuration."""
    connection_timeout: float
    data_freshness_timeout: float
    stale_reconnect_timeout: float


@dataclass
class LoggingConfig:
    """Logging configuration."""
    level: str
    log_directory: str
    console_output: bool
    max_log_files: int


@dataclass
class SafetyConfig:
    """Safety and validation configuration."""
    dry_run: bool
    allocation_tolerance: float
    enable_health_checks: bool


@dataclass
class PortfolioConfig:
    """Portfolio configuration."""
    allocation: dict[str, Decimal]
    total_investment: Decimal


@dataclass
class APIConfig:
    """API credentials configuration."""
    api_key: str
    api_secret: str


@dataclass
class TradeResult:
    """Result of a single product's buy."""
    product_id: str
    success: bool
    quote_amount: Decimal
    filled_size: Decimal
    filled_value: Decimal
    execution_time: float
    attempts: int
    completion_percentage: Decimal = Decimal('0')
    error_message: Optional[str] = None


@dataclass
class TradingSummary:
    """Summary of all trading activity."""
    total_trades: int
    successful_trades: int
    failed_trades: int
    total_execution_time: float
    results: list[TradeResult] = field(default_factory=list)
