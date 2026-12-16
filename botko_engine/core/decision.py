"""Read-only strategy/risk/position decision orchestration.

This layer produces auditable previews only. It has deliberately no broker or
OrderService dependency and cannot submit orders.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass(frozen=True)
class Decision:
    instrument: str
    signal: str
    approved: bool
    executable: bool
    reason: str
    strategy_result: dict[str, Any]
    position: dict[str, str] | None = None
    risk: dict[str, str] | None = None


def _positive(value: Any, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field}") from exc
    if not number.is_finite() or (number < 0 if allow_zero else number <= 0):
        raise ValueError(f"Invalid {field}")
    return number


class DecisionEngine:
    """Evaluate strategy, reconcile ledger position, and assess risk; never execute."""

    def __init__(self, strategy, position_manager, risk_manager):
        self.strategy = strategy
        self.positions = position_manager
        self.risk = risk_manager

    def evaluate(
        self,
        *,
        instrument: str,
        timeframe: str,
        account: dict,
        market: dict,
        exchange_rules: dict,
    ) -> Decision:
        pair = str(instrument or "").strip().upper()
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only OKX EEA SPOT pairs quoted in USDC are supported")
        if not isinstance(account, dict) or str(account.get("mode", "")).upper() != "DEMO":
            raise ValueError("Account mode must be explicitly DEMO")
        if not isinstance(market, dict) or market.get("valid") is not True:
            raise ValueError("Market snapshot is missing or not validated")
        if not isinstance(exchange_rules, dict):
            raise ValueError("Exchange instrument rules are missing")

        # Rebuild from confirmed fills first. Any unexplained inventory is a hard stop.
        position = self.positions.get_position(pair, mark_price=market.get("price"))
        position_view = {
            "quantity": str(position.quantity),
            "average_entry_price": str(position.average_entry_price),
            "cost_basis_usdc": str(position.cost_basis_usdc),
            "realized_pnl_usdc": str(position.realized_pnl_usdc),
        }
        raw_signal = self.strategy.evaluate(pair, timeframe)
        if not isinstance(raw_signal, dict):
            raise ValueError("Strategy returned an invalid result")
        signal = str(raw_signal.get("signal", "WAIT")).upper()
        if signal not in {"BUY", "SELL", "HOLD", "WAIT", "BLOCKED", "NO_DATA"}:
            raise ValueError("Strategy returned an unsupported signal")

        if signal == "SELL":
            if position.quantity <= 0:
                return Decision(pair, signal, False, False,
                                "SELL blocked: no reconciled open position", raw_signal, position_view)
            return Decision(pair, signal, False, False,
                            "SELL preview only: exit lifecycle is not implemented", raw_signal, position_view)

        if signal != "BUY":
            return Decision(pair, signal, False, False,
                            raw_signal.get("block_reason") or "No actionable BUY signal",
                            raw_signal, position_view)

        if position.quantity > 0:
            return Decision(pair, signal, False, False,
                            "BUY blocked: reconciled position already exists", raw_signal, position_view)

        total_exposure = _positive(account.get("total_exposure_usdc"), "total exposure", allow_zero=True)
        open_positions = account.get("open_positions")
        if isinstance(open_positions, bool) or not isinstance(open_positions, int) or open_positions < 0:
            raise ValueError("Invalid open positions count")
        price = _positive(market.get("price"), "market price")
        stop = _positive(market.get("stop_price"), "stop price")
        available = _positive(account.get("available_usdc"), "available USDC", allow_zero=True)
        equity = _positive(account.get("equity_usdc"), "equity USDC")
        lot = _positive(exchange_rules.get("lotSz"), "lotSz")
        minimum = _positive(exchange_rules.get("minSz"), "minSz")
        min_notional = _positive(exchange_rules.get("minNotional", "0"), "minNotional", allow_zero=True)

        risk_decision = self.risk.assess_buy(
            instrument=pair,
            available_usdc=available,
            equity_usdc=equity,
            entry_price=price,
            stop_price=stop,
            current_position_usdc=position.cost_basis_usdc,
            total_exposure_usdc=total_exposure,
            open_positions=open_positions,
            lot_size=lot,
            min_size=minimum,
            min_notional_usdc=min_notional,
        )
        risk_view = {
            "approved": str(risk_decision.approved).lower(),
            "quantity": str(risk_decision.quantity),
            "quote_value_usdc": str(risk_decision.quote_value_usdc),
            "risk_amount_usdc": str(risk_decision.risk_amount_usdc),
            "reason": risk_decision.reason,
        }
        if not risk_decision.approved:
            return Decision(pair, signal, False, False, risk_decision.reason,
                            raw_signal, position_view, risk_view)
        return Decision(pair, signal, True, False,
                        "BUY passed strategy and risk preview; order execution remains DISABLED",
                        raw_signal, position_view, risk_view)
