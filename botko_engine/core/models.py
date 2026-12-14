"""Typed domain models shared by engine modules."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Side = Literal["buy", "sell"]

@dataclass(frozen=True)
class ExecutionFill:
    exchange: str
    account_mode: str
    instrument: str
    order_id: str
    client_order_id: str
    trade_id: str
    side: Side
    quantity: Decimal
    price: Decimal
    fee: Decimal
    fee_currency: str
    timestamp_ms: int
    base_currency: str = ""
    quote_currency: str = ""
    net_base_qty: Decimal | None = None
    rebate: Decimal = Decimal("0")
    rebate_currency: str = ""

    def __post_init__(self) -> None:
        if self.account_mode != "DEMO":
            raise ValueError("Botko Engine prijíma iba DEMO fill-y.")
        if self.exchange != "OKX":
            raise ValueError("ExecutionFill podporuje iba OKX.")
        if not self.instrument or not self.instrument.endswith("-USDC"):
            raise ValueError("Povolené sú iba SPOT instrumenty s quote menou USDC.")
        if not self.order_id or not self.trade_id:
            raise ValueError("Fill musí obsahovať ordId aj tradeId.")
        if self.side not in ("buy", "sell"):
            raise ValueError("Neplatná strana obchodu.")
        if self.quantity <= 0 or self.price <= 0:
            raise ValueError("Množstvo a cena fillu musia byť kladné.")
        if self.timestamp_ms <= 0:
            raise ValueError("Fill musí obsahovať platný timestamp v ms.")
        if self.fee_currency == "":
            raise ValueError("Fill musí obsahovať menu poplatku.")
        if self.net_base_qty is not None and self.net_base_qty < 0:
            raise ValueError("Čisté množstvo nemôže byť záporné.")
