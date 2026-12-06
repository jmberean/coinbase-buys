"""
Type definitions for the trading bot.

All money / size values are Decimal end-to-end to avoid float rounding.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Optional

# Terminal order states on Coinbase Advanced Trade
TERMINAL_STATUSES = frozenset({'FILLED', 'CANCELLED', 'EXPIRED', 'FAILED'})

OrderStatus = Literal[
    'PENDING', 'OPEN', 'FILLED', 'CANCELLED', 'CANCEL_QUEUED',
    'EXPIRED', 'FAILED', 'UNKNOWN',
]
PricingStrategy = Literal['join-bid', 'below-ask']


@dataclass(frozen=True)
class ProductSpec:
    """Trading rules for one product, parsed once into exact Decimals."""
    product_id: str
    status: str
    base_min_size: Decimal
    base_max_size: Decimal
    quote_min_size: Decimal
    quote_max_size: Decimal
    base_increment: Decimal
    quote_increment: Decimal
    price_increment: Decimal
    trading_disabled: bool = False
    is_disabled: bool = False
    cancel_only: bool = False

    DECIMAL_FIELDS = (
        'base_min_size', 'base_max_size', 'quote_min_size', 'quote_max_size',
        'base_increment', 'quote_increment', 'price_increment',
    )
    FLAG_FIELDS = ('trading_disabled', 'is_disabled', 'cancel_only')

    @classmethod
    def parse(cls, product_id: str, source) -> "ProductSpec":
        """Build from a dict (JSON file) or an object with attributes (SDK response)."""
        def get(name, default=None):
            if isinstance(source, dict):
                return source.get(name, default)
            return getattr(source, name, default)

        missing = [f for f in cls.DECIMAL_FIELDS if get(f) in (None, '')]
        if missing:
            raise ValueError(f"{product_id} spec is missing {', '.join(missing)}")
        return cls(
            product_id=product_id,
            status=str(get('status') or ''),
            **{f: Decimal(str(get(f))) for f in cls.DECIMAL_FIELDS},
            **{f: bool(get(f, False)) for f in cls.FLAG_FIELDS},
        )

    @property
    def accepts_new_orders(self) -> bool:
        online = self.status.lower() in ('', 'online')
        return online and not (self.trading_disabled or self.is_disabled or self.cancel_only)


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
class NetworkConfig:
    """Network configuration."""
    force_ipv4: bool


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
    """Portfolio configuration: exact USD amount to buy per product."""
    allocation: dict[str, Decimal]
    total_investment: Decimal
    amounts: dict[str, Decimal] = field(default_factory=dict)

    def __post_init__(self):
        if not self.amounts:
            self.amounts = {p: self.total_investment * pct for p, pct in self.allocation.items()}


@dataclass
class APIConfig:
    """API credentials configuration."""
    api_key: str
    api_secret: str
    secret_source: str = ".env"   # ".env" or "keychain"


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
