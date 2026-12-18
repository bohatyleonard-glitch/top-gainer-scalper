"""Build Botko-owned open positions from reconciled OKX DEMO fills.

The fill ledger is authoritative. This module never queries balances as a proxy
for ownership and never submits orders.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

ZERO = Decimal("0")
DUST_RATIO = Decimal("1000")  # remainder below 0.1 % of the sold holding
BOTKO_PREFIXES = ("BKO", "BKS")


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Neplatná hodnota {field} v účtovných filloch.") from exc
    if not result.is_finite():
        raise ValueError(f"Nekonečná alebo NaN hodnota {field} v účtovných filloch.")
    return result


@dataclass(frozen=True)
class Position:
    instrument: str
    base_currency: str
    quote_currency: str
    quantity: Decimal
    average_entry_price: Decimal
    remaining_cost_usdc: Decimal
    opened_at_ms: int
    last_fill_at_ms: int
    buy_fills: int
    sell_fills: int

    @property
    def is_open(self) -> bool:
        return self.quantity > ZERO

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument, "base_currency": self.base_currency,
            "quote_currency": self.quote_currency, "quantity": format(self.quantity, "f"),
            "average_entry_price": format(self.average_entry_price, "f"),
            "remaining_cost_usdc": format(self.remaining_cost_usdc, "f"),
            "opened_at_ms": self.opened_at_ms, "last_fill_at_ms": self.last_fill_at_ms,
            "buy_fills": self.buy_fills, "sell_fills": self.sell_fills, "mode": "DEMO",
        }


class PositionManager:
    """Derive open positions from Botko-tagged, fully reconciled fill rows."""

    def __init__(self, state_store, *, prefixes: tuple[str, ...] = BOTKO_PREFIXES):
        if state_store is None or not callable(getattr(state_store, "list_fills", None)):
            raise ValueError("PositionManager vyžaduje SQLite store s list_fills().")
        normalized = tuple(str(prefix).upper() for prefix in prefixes)
        if not normalized or any(prefix not in BOTKO_PREFIXES for prefix in normalized):
            raise ValueError("PositionManager povoľuje iba Botko prefixy BKO/BKS.")
        self.store = state_store
        self.prefixes = normalized

    def list_open_positions(self) -> list[Position]:
        positions: dict[str, dict[str, Any]] = {}
        for fill in self.store.list_fills():
            if str(fill.get("exchange", "")).upper() != "OKX":
                continue
            if str(fill.get("account_mode", "")).upper() != "DEMO":
                continue
            instrument = str(fill.get("instrument", "")).upper()
            if not instrument.endswith("-USDC"):
                continue
            client_id = str(fill.get("client_order_id", "")).upper()
            if not client_id.startswith(self.prefixes):
                continue
            side = str(fill.get("side", "")).lower()
            if side not in {"buy", "sell"}:
                raise ValueError(f"Neznáma strana fillu pre {instrument}.")
            qty = _decimal(fill.get("net_base_qty", fill.get("quantity", "0")), "net_base_qty")
            raw_qty = _decimal(fill.get("quantity", "0"), "quantity")
            price = _decimal(fill.get("price", "0"), "price")
            fee = _decimal(fill.get("fee", "0"), "fee")
            if qty < ZERO or raw_qty <= ZERO or price <= ZERO:
                raise ValueError(f"Neplatné množstvo alebo cena fillu pre {instrument}.")
            if qty == ZERO:
                continue
            base = str(fill.get("base_currency") or instrument.split("-", 1)[0]).upper()
            quote = str(fill.get("quote_currency") or "USDC").upper()
            if base != instrument.split("-", 1)[0] or quote != "USDC":
                raise ValueError(f"Fill {instrument} má nekonzistentné meny.")
            fee_ccy = str(fill.get("fee_currency", "")).upper()
            timestamp = int(fill.get("timestamp_ms") or 0)
            if timestamp <= 0:
                raise ValueError(f"Fill {instrument} nemá platný timestamp.")

            item = positions.setdefault(instrument, {
                "qty": ZERO, "cost": ZERO, "opened": 0, "last": 0,
                "buys": 0, "sells": 0, "base": base, "quote": quote,
            })
            item["last"] = max(item["last"], timestamp)
            if side == "buy":
                # OKX fee is signed: a negative USDC fee increases acquisition cost.
                quote_cost = raw_qty * price - fee if fee_ccy == "USDC" else raw_qty * price
                if quote_cost < ZERO:
                    raise ValueError(f"BUY fill {instrument} má zápornú obstarávaciu cenu.")
                if item["qty"] == ZERO or item.get("ended"):
                    item["opened"] = timestamp
                    item["ended"] = False
                item["qty"] += qty
                item["cost"] += quote_cost
                item["buys"] += 1
            else:
                if qty > item["qty"]:
                    raise ValueError(
                        f"SELL fill {instrument} prevyšuje Botko evidovanú pozíciu; "
                        "pozícia vyžaduje kontrolu účtovníctva."
                    )
                before = item["qty"]
                if item["qty"] > ZERO:
                    item["cost"] -= (item["cost"] / item["qty"]) * qty
                item["qty"] -= qty
                item["sells"] += 1
                if item["qty"] == ZERO:
                    item["cost"] = ZERO
                    item["opened"] = 0
                elif item["qty"] * DUST_RATIO < before:
                    # Only a fee-rounding remainder is left: the trade is over, so the
                    # next BUY starts a new holding (quantity stays exact). Exit
                    # state is keyed by opened_at, so the old trade's peaks are not reused.
                    item["ended"] = True

        result = []
        for instrument, item in positions.items():
            if item["qty"] <= ZERO:
                continue
            result.append(Position(
                instrument=instrument, base_currency=item["base"], quote_currency=item["quote"],
                quantity=item["qty"], average_entry_price=item["cost"] / item["qty"],
                remaining_cost_usdc=item["cost"], opened_at_ms=item["opened"],
                last_fill_at_ms=item["last"], buy_fills=item["buys"], sell_fills=item["sells"],
            ))
        return sorted(result, key=lambda p: p.instrument)

    def get_open_position(self, instrument: str) -> Position | None:
        normalized = str(instrument or "").upper()
        if not normalized.endswith("-USDC"):
            raise ValueError("Povolené sú iba SPOT páry s USDC.")
        return next((p for p in self.list_open_positions() if p.instrument == normalized), None)
