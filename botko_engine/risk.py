"""Portfolio-aware pre-trade risk checks for Botko Engine.

This module is deliberately side-effect free: it never submits orders and
never changes account state. All monetary calculations use Decimal.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN


def _decimal(value, name: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be finite and {qualifier}")
    return result


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("lot_size must be positive")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


@dataclass(frozen=True)
class RiskLimits:
    """Hard portfolio limits. Percentages are expressed as percent, e.g. 1 = 1%."""

    max_order_usdc: Decimal = Decimal("100")
    max_position_usdc: Decimal = Decimal("250")
    max_total_exposure_usdc: Decimal = Decimal("1000")
    max_open_positions: int = 4
    risk_per_trade_pct: Decimal = Decimal("1")
    usdc_reserve_pct: Decimal = Decimal("1")

    def __post_init__(self):
        for name in ("max_order_usdc", "max_position_usdc", "max_total_exposure_usdc"):
            value = _decimal(getattr(self, name), name)
            object.__setattr__(self, name, value)
        for name in ("risk_per_trade_pct", "usdc_reserve_pct"):
            value = _decimal(getattr(self, name), name, allow_zero=True)
            object.__setattr__(self, name, value)
        if self.max_order_usdc > self.max_position_usdc:
            raise ValueError("max_order_usdc cannot exceed max_position_usdc")
        if self.max_position_usdc > self.max_total_exposure_usdc:
            raise ValueError("max_position_usdc cannot exceed max_total_exposure_usdc")
        if (isinstance(self.max_open_positions, bool)
                or int(self.max_open_positions) < 1
                or int(self.max_open_positions) > 10):
            raise ValueError("max_open_positions must be between 1 and 10")
        object.__setattr__(self, "max_open_positions", int(self.max_open_positions))
        if self.risk_per_trade_pct > 100 or self.usdc_reserve_pct >= 100:
            raise ValueError("Risk percentages are outside their valid range")


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    instrument: str
    quantity: Decimal
    quote_value_usdc: Decimal
    risk_amount_usdc: Decimal
    reason: str


class RiskManager:
    """Fail-closed position sizing and portfolio exposure checks."""

    def __init__(self, limits: RiskLimits | None = None):
        self.limits = limits or RiskLimits()

    def assess_buy(
        self,
        *,
        instrument: str,
        available_usdc,
        equity_usdc,
        entry_price,
        stop_price,
        current_position_usdc=0,
        total_exposure_usdc=0,
        open_positions=0,
        lot_size="0.00000001",
        min_size="0.00000001",
        min_notional_usdc="0",
    ) -> RiskDecision:
        pair = str(instrument or "").strip().upper()
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only SPOT instruments quoted in USDC are allowed")
        base = pair.split("-", 1)[0]
        if not base:
            raise ValueError("Instrument base currency is missing")

        available = _decimal(available_usdc, "available_usdc", allow_zero=True)
        equity = _decimal(equity_usdc, "equity_usdc")
        price = _decimal(entry_price, "entry_price")
        stop = _decimal(stop_price, "stop_price")
        current_position = _decimal(current_position_usdc, "current_position_usdc", allow_zero=True)
        exposure = _decimal(total_exposure_usdc, "total_exposure_usdc", allow_zero=True)
        lot = _decimal(lot_size, "lot_size")
        minimum = _decimal(min_size, "min_size")
        min_notional = _decimal(min_notional_usdc, "min_notional_usdc", allow_zero=True)

        def reject(reason: str) -> RiskDecision:
            return RiskDecision(False, pair, Decimal("0"), Decimal("0"), Decimal("0"), reason)

        if stop >= price:
            return reject("Stop price must be below entry price for a long SPOT position")
        if int(open_positions) < 0:
            raise ValueError("open_positions cannot be negative")
        if int(open_positions) >= self.limits.max_open_positions:
            return reject("Maximum number of open positions reached")
        if current_position >= self.limits.max_position_usdc:
            return reject("Maximum position exposure reached")
        if exposure >= self.limits.max_total_exposure_usdc:
            return reject("Maximum portfolio exposure reached")

        risk_budget = equity * self.limits.risk_per_trade_pct / Decimal("100")
        stop_distance_pct = (price - stop) / price
        if stop_distance_pct <= 0:
            return reject("Invalid stop distance")
        risk_limited_quote = risk_budget / stop_distance_pct if risk_budget > 0 else Decimal("0")
        order_cap = min(
            self.limits.max_order_usdc,
            self.limits.max_position_usdc - current_position,
            self.limits.max_total_exposure_usdc - exposure,
            risk_limited_quote,
        )
        spendable = available * (Decimal("1") - self.limits.usdc_reserve_pct / Decimal("100"))
        quote_cap = min(order_cap, spendable)
        if quote_cap <= 0:
            return reject("No USDC available within configured risk limits")

        quantity = _floor_step(quote_cap / price, lot)
        quote_value = quantity * price
        if quantity < minimum:
            return reject("Calculated quantity is below exchange minimum size")
        if quote_value < min_notional:
            return reject("Calculated order value is below exchange minimum notional")
        if quote_value > self.limits.max_order_usdc:
            return reject("Calculated order exceeds maximum order exposure")

        risk_amount = quote_value * stop_distance_pct
        return RiskDecision(
            True, pair, quantity, quote_value, risk_amount,
            "Approved by portfolio risk limits; order submission is still separately gated",
        )
