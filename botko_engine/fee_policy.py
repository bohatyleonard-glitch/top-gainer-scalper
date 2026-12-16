"""Conservative base-asset fee reserve shared by every SELL path.

The 1% reserve is a fail-safe, not a claim about the configured OKX fee.
Do not relax it until the authenticated DEMO fee profile and actual fills
have been verified against the account.
"""
from decimal import Decimal, ROUND_DOWN

SELL_BASE_FEE_RESERVE_RATE = Decimal("0.01")
SELL_BASE_FEE_RESERVE_FACTOR = Decimal("1") + SELL_BASE_FEE_RESERVE_RATE


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise ValueError("Invalid OKX lotSz")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def max_sellable_base(inventory: Decimal, lot_size: Decimal) -> Decimal:
    """Maximum gross base quantity while preserving the configured reserve."""
    if not inventory.is_finite() or inventory < 0:
        raise ValueError("Invalid base inventory")
    return floor_to_step(inventory / SELL_BASE_FEE_RESERVE_FACTOR, lot_size)


def required_base_balance(gross_sell_size: Decimal) -> Decimal:
    """Exchange free base balance required for gross SELL plus fee headroom."""
    if not gross_sell_size.is_finite() or gross_sell_size <= 0:
        raise ValueError("Invalid gross SELL size")
    return gross_sell_size * SELL_BASE_FEE_RESERVE_FACTOR
