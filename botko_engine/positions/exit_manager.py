"""Protective exit decision engine. Decisions only; no order submission."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

ZERO = Decimal("0")
HUNDRED = Decimal("100")
STATE_NAMESPACE = "BOTKO_EXIT_MANAGER_V1"


def _number(value: Any, name: str, *, allow_zero: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Neplatná hodnota {name}.") from exc
    if not result.is_finite() or result < ZERO or (not allow_zero and result == ZERO):
        raise ValueError(f"Hodnota {name} musí byť konečná a nezáporná.")
    return result


@dataclass(frozen=True)
class ExitSettings:
    stop_loss_pct: Decimal = Decimal("2.55")
    break_even_activation_pct: Decimal = Decimal("0.50")
    break_even_reserve_pct: Decimal = Decimal("0.45")
    trailing_activation_pct: Decimal = Decimal("0.75")
    trailing_gap_pct: Decimal = Decimal("0.35")

    def validate(self) -> None:
        for name in (
            "stop_loss_pct", "break_even_activation_pct", "break_even_reserve_pct",
            "trailing_activation_pct", "trailing_gap_pct",
        ):
            _number(getattr(self, name), name)
        if self.stop_loss_pct >= HUNDRED or self.trailing_gap_pct >= HUNDRED:
            raise ValueError("Stop Loss a TTP odstup musia byť menšie ako 100 %.")
        if self.break_even_reserve_pct > self.break_even_activation_pct:
            raise ValueError("BE rezerva nesmie byť vyššia ako aktivačná hranica.")


@dataclass(frozen=True)
class ExitDecision:
    instrument: str
    action: str
    reason: str
    stop_price: Decimal | None
    peak_price: Decimal
    observed_high: Decimal
    observed_low: Decimal
    candle_timestamp_ms: int
    mode: str = "DEMO"
    order_submitted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument, "action": self.action, "reason": self.reason,
            "stop_price": format(self.stop_price, "f") if self.stop_price is not None else None,
            "peak_price": format(self.peak_price, "f"),
            "observed_high": format(self.observed_high, "f"),
            "observed_low": format(self.observed_low, "f"),
            "candle_timestamp_ms": self.candle_timestamp_ms,
            "mode": "DEMO", "order_submitted": False,
        }


class ExitManager:
    """Evaluate confirmed candle highs/lows against persistent protective-stop state."""

    def __init__(self, state_store, settings: ExitSettings | None = None):
        self.store = state_store
        self.settings = settings or ExitSettings()
        self.settings.validate()
        if self.store is None or not callable(getattr(self.store, "load_strategy_states", None)):
            raise ValueError("ExitManager vyžaduje persistentný SQLite store.")

    def evaluate(self, position, candle: dict[str, Any]) -> ExitDecision:
        if not position or not getattr(position, "is_open", False):
            raise ValueError("Exit Manager potrebuje otvorenú pozíciu.")
        instrument = str(position.instrument).upper()
        if not instrument.endswith("-USDC"):
            raise ValueError("Exit Manager povoľuje iba USDC SPOT pozície.")
        if not isinstance(candle, dict) or str(candle.get("confirm", "")) != "1":
            raise ValueError("Exit Manager vyhodnocuje iba potvrdené OKX sviečky.")
        timestamp = int(candle.get("timestamp_ms") or candle.get("ts") or 0)
        if timestamp <= 0:
            raise ValueError("Sviečka nemá platný timestamp.")
        if timestamp < int(position.opened_at_ms):
            raise ValueError("Sviečka predchádza otvoreniu pozície.")
        high = _number(candle.get("high"), "high", allow_zero=False)
        low = _number(candle.get("low"), "low", allow_zero=False)
        close = _number(candle.get("close"), "close", allow_zero=False)
        if low > high or close < low or close > high:
            raise ValueError("OHLC sviečky je nekonzistentné.")
        entry = _number(position.average_entry_price, "average_entry_price", allow_zero=False)

        states = self.store.load_strategy_states(STATE_NAMESPACE)
        previous = states.get(instrument, {})
        if previous and int(previous.get("opened_at_ms") or 0) == int(position.opened_at_ms):
            peak = max(_number(previous.get("peak_price"), "peak_price", allow_zero=False), high)
            last_ts = int(previous.get("last_candle_timestamp_ms") or 0)
            if timestamp < last_ts:
                raise ValueError("Exit Manager odmieta staršiu sviečku.")
            # Reprocessing the same confirmed candle is idempotent: keep the
            # persisted peak and return the same decision rather than losing a
            # signal when an API response is retried.
        else:
            peak = high
        self.store.save_strategy_state(STATE_NAMESPACE, instrument, {
            "opened_at_ms": int(position.opened_at_ms),
            "peak_price": format(peak, "f"),
            "last_candle_timestamp_ms": timestamp,
        }, timestamp)

        settings = self.settings
        stop = entry * (HUNDRED - settings.stop_loss_pct) / HUNDRED
        reason = "STOP_LOSS"
        best_stop = stop
        if peak >= entry * (HUNDRED + settings.break_even_activation_pct) / HUNDRED:
            be_stop = entry * (HUNDRED + settings.break_even_reserve_pct) / HUNDRED
            if be_stop > best_stop:
                best_stop, reason = be_stop, "BREAK_EVEN"
        if peak >= entry * (HUNDRED + settings.trailing_activation_pct) / HUNDRED:
            trailing_stop = peak * (HUNDRED - settings.trailing_gap_pct) / HUNDRED
            if trailing_stop > best_stop:
                best_stop, reason = trailing_stop, "TRAILING_TTP"

        action = "EXIT_SIGNAL" if low <= best_stop else "HOLD"
        return ExitDecision(
            instrument=instrument, action=action, reason=reason if action == "EXIT_SIGNAL" else "NO_EXIT",
            stop_price=best_stop, peak_price=peak, observed_high=high, observed_low=low,
            candle_timestamp_ms=timestamp,
        )
