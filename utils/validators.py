"""
Validation and sanitization utilities for the trading bot.
"""

import re
from decimal import Decimal
from typing import Optional

from models.types import ProductSpec

# Coinbase rejects orders under $1. Order sizes are rounded *down* to the coin's
# size step so we never overspend, which turns a $1.00 order into ~$0.9994 - so
# each coin needs at least $1.01 to stay above the exchange minimum.
MIN_ORDER_USD = Decimal('1.01')
MIN_ORDER_HINT = "Coinbase's $1 minimum plus a cent for rounding"


def validate_portfolio_allocation(
    allocation: dict[str, Decimal],
    tolerance: Decimal = Decimal('0.01'),
) -> tuple[bool, list[str]]:
    """Validate portfolio allocation percentages and product IDs."""
    issues: list[str] = []

    if not allocation:
        return False, ["Portfolio allocation is empty"]

    for product_id, pct in allocation.items():
        if pct < 0:
            issues.append(f"{product_id} has negative allocation: {pct}")
        elif pct == 0:
            issues.append(f"{product_id} has zero allocation")
        if not re.fullmatch(r'[A-Z0-9]{1,15}-USD', product_id):
            issues.append(f"Invalid product ID format: {product_id} (expected format: XXX-USD)")

    total = sum(allocation.values(), Decimal('0'))
    if abs(total - Decimal('1')) > tolerance:
        issues.append(f"Portfolio allocation sums to {total}, expected 1.0 ± {tolerance}")

    return not issues, issues


def validate_investment_amount(
    total_investment: Decimal,
    allocation: dict[str, Decimal],
    min_per_asset: Decimal = MIN_ORDER_USD,
) -> tuple[bool, list[str]]:
    """Validate total investment and per-asset minimums."""
    issues: list[str] = []

    if total_investment <= 0:
        issues.append(f"Total investment must be positive, got: ${total_investment}")

    for product_id, pct in allocation.items():
        amount = total_investment * pct
        if amount < min_per_asset:
            issues.append(
                f"{product_id} allocation ${amount:.2f} is below minimum ${min_per_asset:.2f}"
            )

    return not issues, issues


def validate_order_size(
    product_id: str,
    quote_amount: Decimal,
    base_size: Decimal,
    product_spec: ProductSpec,
) -> tuple[bool, list[str]]:
    """Validate an order against Coinbase min/max size limits."""
    issues: list[str] = []

    base_min, base_max = product_spec.base_min_size, product_spec.base_max_size
    quote_min, quote_max = product_spec.quote_min_size, product_spec.quote_max_size

    if base_size <= 0 or base_size < base_min:
        issues.append(f"{product_id}: base size {base_size} is below minimum {base_min}")
    if base_size > base_max:
        issues.append(f"{product_id}: base size {base_size} exceeds maximum {base_max}")
    if quote_amount < quote_min:
        issues.append(f"{product_id}: quote ${quote_amount:.2f} is below minimum ${quote_min}")
    if quote_amount > quote_max:
        issues.append(f"{product_id}: quote ${quote_amount:.2f} exceeds maximum ${quote_max}")

    return not issues, issues


def validate_api_credentials(
    api_key: Optional[str], api_secret: Optional[str]
) -> tuple[bool, list[str]]:
    """Basic presence/shape checks for API credentials."""
    issues: list[str] = []

    if not api_key or not api_key.strip():
        issues.append("API key is missing or empty")
    elif len(api_key.strip()) < 10:
        issues.append("API key appears to be too short")

    if not api_secret or not api_secret.strip():
        issues.append("API secret is missing or empty")
    elif len(api_secret.strip()) < 10:
        issues.append("API secret appears to be too short")

    return not issues, issues


def validate_market_data(
    best_bid: Optional[Decimal], best_ask: Optional[Decimal]
) -> tuple[bool, list[str]]:
    """Validate a top-of-book quote."""
    issues: list[str] = []

    if best_bid is None or best_bid <= 0:
        issues.append(f"Best bid is not positive: {best_bid}")
    if best_ask is None or best_ask <= 0:
        issues.append(f"Best ask is not positive: {best_ask}")
    if not issues and best_ask <= best_bid:
        issues.append(f"Ask {best_ask} is not above bid {best_bid} (crossed/locked book)")

    return not issues, issues


# --- Secret redaction -------------------------------------------------------

_SECRET_PATTERNS = [
    # PEM private keys (Coinbase CDP secrets), including escaped-newline form
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----', re.DOTALL),
    # JWTs / bearer tokens
    re.compile(r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
    re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._-]+'),
    # key=value / "key": "value" forms
    re.compile(r'(?i)((?:api_?key|api_?secret|secret|token|password|authorization)["\']?\s*[:=]\s*["\']?)[^\s"\',)}]+'),
    # CDP API key names
    re.compile(r'organizations/[0-9a-f-]+/apiKeys/[0-9a-f-]+'),
]

_registered_secrets: list[str] = []


def register_secret(value: Optional[str]) -> None:
    """Register an exact secret value so it is always redacted from output."""
    if not value or len(value) < 8:
        return
    for v in {value, value.replace("\n", "\\n")}:
        if v not in _registered_secrets:
            _registered_secrets.append(v)
    # Also redact each non-trivial line of multi-line secrets (e.g. PEM body)
    for line in value.splitlines():
        line = line.strip()
        if len(line) >= 16 and 'BEGIN' not in line and 'END' not in line:
            if line not in _registered_secrets:
                _registered_secrets.append(line)


def redact(text: str) -> str:
    """Remove registered secret values and secret-looking patterns from text."""
    if not text:
        return text
    for secret in _registered_secrets:
        if secret in text:
            text = text.replace(secret, '***REDACTED***')
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(lambda m: m.group(1) + '***REDACTED***', text)
        else:
            text = pattern.sub('***REDACTED***', text)
    return text


def sanitize_error_message(error_message, max_length: int = 500) -> str:
    """Redact secrets from an error message and truncate it for logging."""
    if not error_message:
        return "Unknown error"
    return redact(str(error_message))[:max_length]
