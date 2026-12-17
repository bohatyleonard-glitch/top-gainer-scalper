"""Fill-ledger position accounting for Botko Engine.

Positions are derived from confirmed OKX fills, never from strategy signals or
order acknowledgements. This module does not submit orders.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


class PositionReconciliationError(RuntimeError):
    """The fill ledger cannot safely explain the requested inventory."""


def _d(value, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PositionReconciliationError(f"Invalid {field} in confirmed fill ledger") from exc
    if not result.is_finite():
        raise PositionReconciliationError(f"Non-finite {field} in confirmed fill ledger")
    return result


@dataclass(frozen=True)
class PositionSnapshot:
    instrument: str
    base_currency: str
    quote_currency: str
    quantity: Decimal
    average_entry_price: Decimal
    cost_basis_usdc: Decimal
    realized_pnl_usdc: Decimal
    mark_price: Decimal | None = None
    unrealized_pnl_usdc: Decimal | None = None
    strategy_id: str = ""

    @property
    def is_open(self) -> bool:
        return self.quantity > 0


class PositionManager:
    """Rebuild spot inventory and average-cost PnL from immutable confirmed fills."""

    def __init__(self, store):
        self.store = store

    def get_positions(self, mark_prices: dict[str, Decimal | str] | None = None) -> list[PositionSnapshot]:
        fills = self.store.list_fills()
        grouped: dict[str, list[dict]] = {}
        for fill in fills:
            instrument = str(fill.get("instrument") or "").upper()
            if not instrument.endswith("-USDC"):
                raise PositionReconciliationError(
                    f"Unexpected instrument {instrument!r}; Botko position ledger accepts USDC SPOT only"
                )
            grouped.setdefault(instrument, []).append(fill)
        return [
            self._rebuild(instrument, rows, (mark_prices or {}).get(instrument))
            for instrument, rows in sorted(grouped.items())
        ]

    def get_position(self, instrument: str, mark_price=None) -> PositionSnapshot:
        pair = str(instrument or "").strip().upper()
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only SPOT instruments quoted in USDC are supported")
        rows = [row for row in self.store.list_fills() if str(row.get("instrument") or "").upper() == pair]
        return self._rebuild(pair, rows, mark_price)

    def get_strategy_position(
        self, strategy_id: str, instrument: str, mark_price=None
    ) -> PositionSnapshot:
        """Rebuild inventory attributable only to confirmed fills from one strategy."""
        key = str(strategy_id or "").strip()
        pair = str(instrument or "").strip().upper()
        if not key:
            raise ValueError("Strategy ID is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only SPOT instruments quoted in USDC are supported")
        fills = self.store.list_strategy_fills(key, pair)
        snapshot = self._rebuild(pair, fills, mark_price)
        return PositionSnapshot(
            instrument=snapshot.instrument,
            base_currency=snapshot.base_currency,
            quote_currency=snapshot.quote_currency,
            quantity=snapshot.quantity,
            average_entry_price=snapshot.average_entry_price,
            cost_basis_usdc=snapshot.cost_basis_usdc,
            realized_pnl_usdc=snapshot.realized_pnl_usdc,
            mark_price=snapshot.mark_price,
            unrealized_pnl_usdc=snapshot.unrealized_pnl_usdc,
            strategy_id=key,
        )

    def get_strategy_position_entry_timestamp_ms(self, strategy_id: str, instrument: str) -> int | None:
        """Return the opening fill timestamp of the currently open strategy position."""
        key = str(strategy_id or "").strip()
        pair = str(instrument or "").strip().upper()
        if not key:
            raise ValueError("Strategy ID is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only SPOT instruments quoted in USDC are supported")

        quantity = Decimal("0")
        opened_at_ms = None
        for fill in self.store.list_strategy_fills(key, pair):
            side = str(fill.get("side") or "").lower()
            net_base = _d(fill.get("net_base_qty", fill.get("quantity")), "net_base_qty")
            timestamp = fill.get("timestamp_ms")
            if net_base <= 0 or isinstance(timestamp, bool):
                raise PositionReconciliationError("Invalid strategy fill quantity or timestamp")
            try:
                timestamp = int(timestamp)
            except (TypeError, ValueError) as exc:
                raise PositionReconciliationError("Invalid strategy fill timestamp") from exc
            if timestamp <= 0:
                raise PositionReconciliationError("Invalid strategy fill timestamp")

            if side == "buy":
                if quantity == 0:
                    opened_at_ms = timestamp
                quantity += net_base
            elif side == "sell":
                if net_base > quantity:
                    raise PositionReconciliationError(
                        "Strategy SELL fills exceed attributed opening inventory"
                    )
                quantity -= net_base
                if quantity == 0:
                    opened_at_ms = None
            else:
                raise PositionReconciliationError(f"Unsupported strategy fill side {side!r}")

        if quantity == 0:
            return None
        if opened_at_ms is None:
            raise PositionReconciliationError("Open strategy inventory has no opening fill timestamp")
        return opened_at_ms

    def get_strategy_positions(self, strategy_id: str) -> list[PositionSnapshot]:
        """Return per-instrument inventory attributed to one strategy."""
        key = str(strategy_id or "").strip()
        if not key:
            raise ValueError("Strategy ID is required")
        grouped: dict[str, list[dict]] = {}
        for fill in self.store.list_strategy_fills(key):
            instrument = str(fill.get("instrument") or "").upper()
            if not instrument.endswith("-USDC"):
                raise PositionReconciliationError(
                    f"Unexpected strategy instrument {instrument!r}; USDC SPOT only"
                )
            grouped.setdefault(instrument, []).append(fill)
        return [
            PositionSnapshot(
                instrument=position.instrument,
                base_currency=position.base_currency,
                quote_currency=position.quote_currency,
                quantity=position.quantity,
                average_entry_price=position.average_entry_price,
                cost_basis_usdc=position.cost_basis_usdc,
                realized_pnl_usdc=position.realized_pnl_usdc,
                mark_price=position.mark_price,
                unrealized_pnl_usdc=position.unrealized_pnl_usdc,
                strategy_id=key,
            )
            for instrument, rows in sorted(grouped.items())
            for position in [self._rebuild(instrument, rows)]
        ]

    @staticmethod
    def _rebuild(instrument: str, fills: list[dict], mark_price=None) -> PositionSnapshot:
        base, quote = instrument.split("-", 1)
        quantity = Decimal("0")
        cost_basis = Decimal("0")
        realized = Decimal("0")

        for fill in fills:
            side = str(fill.get("side") or "").lower()
            qty = _d(fill.get("quantity"), "quantity")
            price = _d(fill.get("price"), "price")
            fee = _d(fill.get("fee", "0"), "fee")
            rebate = _d(fill.get("rebate", "0"), "rebate")
            fee_ccy = str(fill.get("fee_currency") or "").upper()
            rebate_ccy = str(fill.get("rebate_currency") or "").upper()
            net_base = _d(fill.get("net_base_qty", qty), "net_base_qty")
            if qty <= 0 or price <= 0 or net_base < 0:
                raise PositionReconciliationError("Fill quantity, price or net base quantity is invalid")

            gross_quote = qty * price
            quote_fee = fee if fee_ccy == quote else Decimal("0")
            quote_rebate = rebate if rebate_ccy == quote else Decimal("0")

            if side == "buy":
                if net_base <= 0:
                    raise PositionReconciliationError("BUY fill has no positive net base quantity")
                quantity += net_base
                cost_basis += gross_quote - quote_fee - quote_rebate
            elif side == "sell":
                if net_base <= 0:
                    raise PositionReconciliationError("SELL fill has no positive consumed base quantity")
                if net_base > quantity:
                    raise PositionReconciliationError(
                        f"SELL fills consume {net_base} {base}, but ledger explains only {quantity}; "
                        "reconcile opening inventory before managing this position"
                    )
                average_cost = cost_basis / quantity if quantity else Decimal("0")
                removed_cost = average_cost * net_base
                proceeds = gross_quote + quote_fee + quote_rebate
                realized += proceeds - removed_cost
                quantity -= net_base
                cost_basis -= removed_cost
                if quantity == 0:
                    cost_basis = Decimal("0")
            else:
                raise PositionReconciliationError(f"Unsupported fill side {side!r}")

        average = cost_basis / quantity if quantity else Decimal("0")
        mark = _d(mark_price, "mark_price") if mark_price is not None else None
        unrealized = (quantity * mark - cost_basis) if mark is not None else None
        return PositionSnapshot(
            instrument=instrument, base_currency=base, quote_currency=quote,
            quantity=quantity, average_entry_price=average, cost_basis_usdc=cost_basis,
            realized_pnl_usdc=realized, mark_price=mark, unrealized_pnl_usdc=unrealized,
        )
