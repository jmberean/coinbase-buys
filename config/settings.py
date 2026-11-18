"""
Configuration loader for the trading bot.

Loads settings from YAML files and the .env file.
"""

import logging
import os
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

import yaml
from dotenv import dotenv_values

from models.types import (
    APIConfig,
    CircuitBreakerConfig,
    LoggingConfig,
    NetworkConfig,
    PortfolioConfig,
    SafetyConfig,
    TradingConfig,
    WebSocketConfig,
)
from utils.validators import (
    MIN_ORDER_HINT,
    MIN_ORDER_USD,
    validate_api_credentials,
    validate_investment_amount,
    validate_portfolio_allocation,
)

logger = logging.getLogger(__name__)


class ConfigurationError(Exception):
    """Raised when configuration is invalid."""


def _to_decimal(value, name: str) -> Decimal:
    try:
        # str() first so YAML floats like 0.33 become Decimal('0.33'), not binary noise
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise ConfigurationError(f"{name} is not a valid number: {value!r}") from e


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise ConfigurationError(f"Config file not found: {path}")
    with open(path, 'r') as f:
        data = yaml.safe_load(f)
    if not data:
        raise ConfigurationError(f"Config file is empty: {path}")
    return data


def load_portfolio_config(
    portfolio_path: Path = Path("config/portfolio.yaml"),
    tolerance: float = 0.01,
) -> PortfolioConfig:
    """
    Load and validate the portfolio. Two formats are accepted:

      amounts:              # exact USD per product (used by the Mac app)
        BTC-USD: 25
        ETH-USD: 10

      portfolio:            # fractions of total_investment
        BTC-USD: 0.5
      total_investment: 50
    """
    data = _load_yaml(portfolio_path)
    if isinstance(data.get('amounts'), dict):
        return _load_amounts(data['amounts'])
    if 'portfolio' not in data or not isinstance(data['portfolio'], dict):
        raise ConfigurationError("Portfolio config needs an 'amounts' or 'portfolio' section")

    allocation = {
        str(pid): _to_decimal(pct, f"allocation for {pid}")
        for pid, pct in data['portfolio'].items()
    }
    total_investment = _to_decimal(data.get('total_investment', 100), 'total_investment')

    valid, issues = validate_portfolio_allocation(allocation, Decimal(str(tolerance)))
    if not valid:
        raise ConfigurationError(
            "Portfolio allocation validation failed:\n" + "\n".join(f"  - {i}" for i in issues)
        )

    valid, issues = validate_investment_amount(total_investment, allocation)
    if not valid:
        raise ConfigurationError(
            "Investment amount validation failed:\n" + "\n".join(f"  - {i}" for i in issues)
        )

    return PortfolioConfig(allocation=allocation, total_investment=total_investment)


def _load_amounts(raw: dict) -> PortfolioConfig:
    amounts = {str(pid): _to_decimal(v, f"amount for {pid}") for pid, v in raw.items()}
    if not amounts:
        raise ConfigurationError("No products to buy")
    total = sum(amounts.values(), Decimal('0'))
    if total <= 0:
        raise ConfigurationError("Total amount must be positive")
    allocation = {pid: amt / total for pid, amt in amounts.items()}

    issues = validate_portfolio_allocation(allocation)[1]
    for pid, amt in amounts.items():
        if amt < MIN_ORDER_USD:
            issues.append(f"{pid} amount ${amt} is below the ${MIN_ORDER_USD} minimum ({MIN_ORDER_HINT})")
    if issues:
        raise ConfigurationError("Order validation failed:\n" + "\n".join(f"  - {i}" for i in issues))
    return PortfolioConfig(allocation=allocation, total_investment=total, amounts=amounts)


def load_trading_config(config_path: Path = Path("config/config.yaml")) -> dict:
    """Load trading configuration from YAML."""
    data = _load_yaml(config_path)

    t = data.get('trading', {}) or {}
    trading_config = TradingConfig(
        max_chase_time=float(t.get('max_chase_time', 300)),
        max_reprices=int(t.get('max_reprices', 50)),
        min_api_interval=float(t.get('min_api_interval', 0.05)),
        loop_interval=float(t.get('loop_interval', 0.1)),
        min_reprice_interval=float(t.get('min_reprice_interval', 1.0)),
        order_poll_interval=float(t.get('order_poll_interval', 2.0)),
        completion_threshold_percentage=_to_decimal(
            t.get('completion_threshold_percentage', 99.0), 'completion_threshold_percentage'
        ),
        max_concurrent_products=max(1, int(t.get('max_concurrent_products', 10))),
    )

    b = data.get('circuit_breakers', {}) or {}
    circuit_breaker_config = CircuitBreakerConfig(
        max_post_only_failures=int(b.get('max_post_only_failures', 20)),
        max_order_failures=int(b.get('max_order_failures', 5)),
    )

    w = data.get('websocket', {}) or {}
    websocket_config = WebSocketConfig(
        connection_timeout=float(w.get('connection_timeout', 15)),
        data_freshness_timeout=float(w.get('data_freshness_timeout', 5)),
        stale_reconnect_timeout=float(w.get('stale_reconnect_timeout', 15)),
    )

    n = data.get('network', {}) or {}
    network_config = NetworkConfig(force_ipv4=bool(n.get('force_ipv4', True)))

    lg = data.get('logging', {}) or {}
    logging_config = LoggingConfig(
        level=str(lg.get('level', 'INFO')),
        log_directory=str(lg.get('log_directory', 'logs')),
        console_output=bool(lg.get('console_output', True)),
        max_log_files=int(lg.get('max_log_files', 30)),
    )

    s = data.get('safety', {}) or {}
    safety_config = SafetyConfig(
        dry_run=bool(s.get('dry_run', False)),
        allocation_tolerance=float(s.get('allocation_tolerance', 0.01)),
        enable_health_checks=bool(s.get('enable_health_checks', True)),
    )

    return {
        'trading': trading_config,
        'circuit_breaker': circuit_breaker_config,
        'websocket': websocket_config,
        'network': network_config,
        'logging': logging_config,
        'safety': safety_config,
    }


def check_env_file_permissions(env_path: Path) -> list[str]:
    """Return warnings if the .env file is readable by group/others."""
    warnings: list[str] = []
    if os.name != 'posix':
        return warnings
    mode = env_path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        warnings.append(
            f"{env_path} is accessible by other users (mode {stat.filemode(mode)}). "
            f"Run: chmod 600 {env_path}"
        )
    return warnings


def load_api_config(env_path: Path = Path(".env")) -> APIConfig:
    """Load API credentials from the .env file (not from the process environment)."""
    if not env_path.exists():
        raise ConfigurationError(
            f".env file not found at {env_path}\n"
            "Create one with your Coinbase API credentials (see .env.example)."
        )

    values = dotenv_values(str(env_path))
    api_key = values.get("COINBASE_API_KEY")
    api_secret = values.get("COINBASE_API_SECRET")

    valid, issues = validate_api_credentials(api_key, api_secret)
    if not valid:
        raise ConfigurationError(
            "API credentials validation failed:\n" + "\n".join(f"  - {i}" for i in issues)
        )

    # PEM secrets stored on one line in .env use literal "\n"
    secret = (api_secret or "").strip().replace("\\n", "\n")
    return APIConfig(api_key=(api_key or "").strip(), api_secret=secret)


def load_all_config(
    env_path: Path = Path(".env"),
    portfolio_path: Path = Path("config/portfolio.yaml"),
    dry_run: Optional[bool] = None,
) -> dict:
    """Load all configuration. Raises ConfigurationError on any problem."""
    try:
        trading = load_trading_config()
        if dry_run is not None:
            trading['safety'].dry_run = dry_run
        config = {
            'api': load_api_config(env_path),
            'portfolio': load_portfolio_config(
                portfolio_path, tolerance=trading['safety'].allocation_tolerance
            ),
            'env_warnings': check_env_file_permissions(env_path),
        }
        config.update(trading)
        return config
    except ConfigurationError:
        raise
    except Exception as e:
        raise ConfigurationError(f"Failed to load configuration: {type(e).__name__}: {e}") from e
