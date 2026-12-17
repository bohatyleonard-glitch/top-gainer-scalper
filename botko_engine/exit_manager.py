"""Deterministic, candle-confirmed exit management for long SPOT positions.

The manager calculates protective exits only. It has no exchange or order
service dependency and never submits, cancels, or amends an order.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


def _decimal(value, name: str, *, allow_zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not number.is_finite() or (number < 0 if allow_zero else number <= 0):
        raise ValueError(f"Invalid {name}")
    return number


@dataclass(frozen=True)
class ExitSettings:
    stop_loss_pct: Decimal = Decimal("2.55")
    break_even_activation_pct: Decimal = Decimal("0.50")
    break_even_reserve_pct: Decimal = Decimal("0.45")
    trailing_activation_pct: Decimal = Decimal("0.75")
    trailing_gap_pct: Decimal = Decimal("0.35")
    stop_loss_enabled: bool = True
    break_even_enabled: bool = True
    trailing_enabled: bool = True
    candle_sl_enabled: bool = False
    candle_sl_lookback: int = 2

    def __post_init__(self):
        for name in (
            "stop_loss_pct", "break_even_activation_pct",
            "break_even_reserve_pct", "trailing_activation_pct",
            "trailing_gap_pct",
        ):
            value = _decimal(getattr(self, name), name, allow_zero=(name == "break_even_reserve_pct"))
            object.__setattr__(self, name, value)
        if self.stop_loss_pct >= 100:
            raise ValueError("stop_loss_pct must be below 100")
        if self.break_even_reserve_pct >= self.break_even_activation_pct:
            raise ValueError("Break-even reserve must be below its activation threshold")
        if self.trailing_gap_pct >= self.trailing_activation_pct:
            raise ValueError("Trailing gap must be below its activation threshold")
        if isinstance(self.candle_sl_lookback, bool) or not 1 <= int(self.candle_sl_lookback) <= 3:
            raise ValueError("Candle wick SL lookback must be between 1 and 3")
        if not isinstance(self.candle_sl_enabled, bool):
            raise ValueError("candle_sl_enabled must be boolean")
        object.__setattr__(self, "candle_sl_lookback", int(self.candle_sl_lookback))


@dataclass(frozen=True)
class ExitState:
    instrument: str
    entry_price: Decimal
    peak_price: Decimal
    active_stop_price: Decimal
    break_even_activated: bool = False
    trailing_activated: bool = False
    last_candle_ts: int = 0
    exit_pending: bool = False
    exit_reason: str = ""
    strategy_id: str = "__legacy__"
    exit_attempts: int = 0
    last_exit_attempt_ms: int = 0

    @classmethod
    def from_record(cls, record: dict) -> "ExitState":
        """Restore validated state returned by SQLiteStore.get_exit_state()."""
        if not isinstance(record, dict):
            raise ValueError("Invalid persisted exit state record")
        ts = record.get("last_candle_ts")
        if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
            raise ValueError("Invalid persisted exit timestamp")
        be = record.get("break_even_activated")
        ttp = record.get("trailing_activated")
        pending = record.get("exit_pending", 0)
        attempts = record.get("exit_attempts", 0)
        last_attempt = record.get("last_exit_attempt_ms", 0)
        if (be not in (0, 1, False, True) or ttp not in (0, 1, False, True)
                or pending not in (0, 1, False, True)):
            raise ValueError("Invalid persisted exit flags")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise ValueError("Invalid persisted exit attempt count")
        if isinstance(last_attempt, bool) or not isinstance(last_attempt, int) or last_attempt < 0:
            raise ValueError("Invalid persisted exit attempt timestamp")
        return cls(
            instrument=str(record.get("instrument") or "").strip().upper(),
            entry_price=_decimal(record.get("entry_price"), "persisted entry price"),
            peak_price=_decimal(record.get("peak_price"), "persisted peak price"),
            active_stop_price=_decimal(record.get("active_stop_price"), "persisted stop price", allow_zero=True),
            break_even_activated=bool(be),
            trailing_activated=bool(ttp),
            last_candle_ts=ts,
            exit_pending=bool(pending),
            exit_reason=str(record.get("exit_reason") or ""),
            strategy_id=str(record.get("strategy_id") or "__legacy__").strip(),
            exit_attempts=attempts,
            last_exit_attempt_ms=last_attempt,
        )


@dataclass(frozen=True)
class ExitDecision:
    instrument: str
    action: str
    should_exit: bool
    reason: str
    stop_price: Decimal
    state: ExitState


class ExitManager:
    """Manage long-SPOT protective stops using confirmed OHLC candles.

    A candle's low is tested against the stop that was already active before
    that candle. Only after that test is the candle high allowed to raise the
    stop for the next candle. This avoids assuming an intrabar high-before-low
    sequence that OHLC data cannot prove.
    """

    def __init__(self, settings: ExitSettings | None = None):
        self.settings = settings or ExitSettings()

    def initial_stop_price(
        self, *, entry_price, candle_payload: dict | None = None,
        entry_timestamp_ms: int, candle_type: str = "normal",
    ) -> Decimal:
        """Reproduce APEX's optional lowest-wick stop, falling back to percentage SL."""
        entry = _decimal(entry_price, "entry_price")
        if (isinstance(entry_timestamp_ms, bool) or not isinstance(entry_timestamp_ms, int)
                or entry_timestamp_ms <= 0):
            raise ValueError("Invalid initial-stop entry timestamp")
        settings = self.settings
        if settings.candle_sl_enabled:
            rows = candle_payload.get("data") if isinstance(candle_payload, dict) and str(
                candle_payload.get("code")
            ) == "0" else None
            confirmed = []
            # OKX returns newest-first; APEX excludes the last row as the
            # currently forming candle before selecting prior confirmed wicks.
            chronological = list(reversed(rows)) if isinstance(rows, list) else []
            for row in chronological[:-1]:
                    if not isinstance(row, (list, tuple)) or len(row) < 9:
                        continue
                    try:
                        ts = int(str(row[0]))
                        low = _decimal(row[3], "candle low")
                        open_price = _decimal(row[1], "candle open")
                        high = _decimal(row[2], "candle high")
                        close = _decimal(row[4], "candle close")
                    except (ValueError, TypeError):
                        continue
                    if (str(ts) != str(row[0]) or ts > entry_timestamp_ms
                            or str(row[8]) != "1" or high < max(open_price, low, close)
                            or low > min(open_price, high, close)):
                        continue
                    confirmed.append({
                        "timestamp_ms": ts, "open": open_price, "high": high,
                        "low": low, "close": close,
                    })
            if len(confirmed) >= settings.candle_sl_lookback:
                if str(candle_type or "normal").lower() in {"heikin_ashi", "heikin-ashi", "ha"}:
                    ha_lows = []
                    previous_open = None
                    previous_close = None
                    for candle in confirmed:
                        ha_close = (candle["open"] + candle["high"] + candle["low"] + candle["close"]) / Decimal("4")
                        ha_open = (
                            (candle["open"] + candle["close"]) / Decimal("2")
                            if previous_open is None else
                            (previous_open + previous_close) / Decimal("2")
                        )
                        ha_lows.append(min(candle["low"], ha_open, ha_close))
                        previous_open, previous_close = ha_open, ha_close
                    lowest_wick = min(ha_lows[-settings.candle_sl_lookback:])
                else:
                    lowest_wick = min(
                        candle["low"] for candle in confirmed[-settings.candle_sl_lookback:]
                    )
                if Decimal("0") < lowest_wick < entry:
                    return lowest_wick
        if settings.stop_loss_enabled:
            return entry * (Decimal("1") - settings.stop_loss_pct / Decimal("100"))
        return Decimal("0")

    def evaluate(
        self,
        *,
        instrument: str,
        entry_price,
        quantity,
        candle: dict,
        state: ExitState | None = None,
        strategy_id: str = "__legacy__",
    ) -> ExitDecision:
        pair = str(instrument or "").strip().upper()
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Exit manager accepts only USDC-quoted SPOT instruments")
        entry = _decimal(entry_price, "entry_price")
        qty = _decimal(quantity, "quantity")
        if not isinstance(candle, dict) or candle.get("confirmed") is not True:
            raise ValueError("Only confirmed candles may drive exit decisions")
        high = _decimal(candle.get("high"), "candle high")
        low = _decimal(candle.get("low"), "candle low")
        ts = candle.get("timestamp_ms")
        if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
            raise ValueError("Invalid candle timestamp")
        if high < low:
            raise ValueError("Candle high cannot be below candle low")
        if state is not None:
            if state.instrument != pair or state.entry_price != entry or state.strategy_id != strategy_id:
                raise ValueError("Exit state does not match the current position")
            if ts <= state.last_candle_ts:
                raise ValueError("Duplicate or out-of-order candle")
            persisted_peak = _decimal(state.peak_price, "persisted peak price")
            persisted_stop = _decimal(state.active_stop_price, "persisted stop price", allow_zero=True)
            if persisted_peak < entry:
                raise ValueError("Invalid persisted exit state")
            if isinstance(state.last_candle_ts, bool) or not isinstance(state.last_candle_ts, int) or state.last_candle_ts <= 0:
                raise ValueError("Invalid persisted exit timestamp")

        s = self.settings
        initial_stop = (
            entry * (Decimal("1") - s.stop_loss_pct / Decimal("100"))
            if s.stop_loss_enabled else Decimal("0")
        )
        prior_stop = _decimal(state.active_stop_price, "persisted stop price", allow_zero=True) if state else initial_stop
        prior_peak = _decimal(state.peak_price, "persisted peak price") if state else entry
        be_active = state.break_even_activated if state else False
        ttp_active = state.trailing_activated if state else False

        # A previously triggered exit remains pending until confirmed fills flatten the position.
        if state is not None and state.exit_pending:
            pending_reason = state.exit_reason or "Protective exit remains pending"
            return ExitDecision(
                pair, "EXIT", True, pending_reason, prior_stop, state
            )

        # A stop active before this candle is checked before updating its high.
        if prior_stop > 0 and low <= prior_stop:
            pending_reason = "Confirmed candle low touched the previously active protective stop"
            next_state = ExitState(
                pair, entry, prior_peak, prior_stop, be_active, ttp_active, ts,
                True, pending_reason, strategy_id,
            )
            return ExitDecision(
                pair, "EXIT", True, "Confirmed candle low touched the previously active protective stop",
                prior_stop, next_state,
            )

        peak = max(prior_peak, high)
        candidates = [prior_stop] if prior_stop > 0 else []
        if s.break_even_enabled and peak >= entry * (
            Decimal("1") + s.break_even_activation_pct / Decimal("100")
        ):
            be_active = True
            candidates.append(entry * (
                Decimal("1") + s.break_even_reserve_pct / Decimal("100")
            ))
        if s.trailing_enabled and peak >= entry * (
            Decimal("1") + s.trailing_activation_pct / Decimal("100")
        ):
            ttp_active = True
            candidates.append(peak * (
                Decimal("1") - s.trailing_gap_pct / Decimal("100")
            ))

        next_stop = max(candidates) if candidates else Decimal("0")
        next_state = ExitState(pair, entry, peak, next_stop, be_active, ttp_active, ts,
                               strategy_id=strategy_id)
        if ttp_active:
            reason = "Trailing take-profit stop updated for the next confirmed candle"
        elif be_active:
            reason = "Break-even protection updated for the next confirmed candle"
        elif s.stop_loss_enabled:
            reason = "Initial stop-loss remains active"
        else:
            reason = "No protective stop is active"
        return ExitDecision(pair, "HOLD", False, reason, next_stop, next_state)
