"""Pure helpers for turning what the user typed into exact USD amounts."""

import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils.validators import MIN_ORDER_USD as MIN_ORDER  # noqa: E402  (shared with the bot)

CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def parse_money(text: str) -> Decimal:
    """Parse '$1,234.5' -> Decimal('1234.5'). Raises InvalidOperation."""
    return Decimal(text.strip().replace("$", "").replace(",", ""))


def parse_percent(text: str) -> Decimal:
    """Parse '33.3%' -> Decimal('33.3'). Raises InvalidOperation."""
    return Decimal(text.strip().replace("%", ""))


def split_total(total: Decimal, percents: list[Decimal]) -> list[Decimal]:
    """
    Split total into cent amounts by percentage so they add up to exactly total.
    Leftover cents from rounding down go to the rows with the largest remainders.
    """
    raw = [total * p / HUNDRED for p in percents]
    amounts = [r.quantize(CENT, rounding=ROUND_DOWN) for r in raw]
    leftover = int((total - sum(amounts, Decimal("0"))) / CENT)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - amounts[i], reverse=True)
    for i in order[:max(0, leftover)]:
        amounts[i] += CENT
    return amounts


def even_percents(n: int) -> list[Decimal]:
    """n percentages (2 decimals) that add up to exactly 100."""
    if n <= 0:
        return []
    base = (HUNDRED / n).quantize(CENT, rounding=ROUND_DOWN)
    result = [base] * n
    leftover = int((HUNDRED - base * n) / CENT)
    for i in range(leftover):
        result[i] += CENT
    return result


def percents_from_amounts(amounts: list[Decimal]) -> list[Decimal]:
    """Express amounts as percentages (2 decimals) that add up to exactly 100."""
    total = sum(amounts, Decimal("0"))
    if total <= 0:
        return [Decimal("0")] * len(amounts)
    return split_total(HUNDRED, [a / total * HUNDRED for a in amounts])


def validate_total(text: str):
    """Return (Decimal total, None) or (None, error message)."""
    try:
        total = parse_money(text)
    except InvalidOperation:
        return None, "Enter the total to spend"
    if total < MIN_ORDER:
        return None, f"Total must be at least ${MIN_ORDER}"
    if total != total.quantize(CENT):
        return None, "Total: use at most 2 decimals"
    return total, None


__all__ = [
    "CENT", "HUNDRED", "MIN_ORDER", "InvalidOperation", "parse_money", "parse_percent",
    "split_total", "even_percents", "percents_from_amounts", "validate_total",
]
