"""Conservative single-instrument historical replay for APEX 6.12.

This module is simulation-only. It never imports an exchange client or order
service. Signals are evaluated at confirmed candle close and filled no earlier
than the next candle open. Fees and slippage are explicit configurable inputs.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable

from botko_engine.exit_manager import ExitManager, ExitSettings, ExitState
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy


def _decimal(value, name: str, *, allow_zero: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
        raise ValueError(f"Invalid {name}")
    return result


@dataclass(frozen=True)
class BacktestConfig:
    initial_balance_usdc: Decimal = Decimal("1000")
    order_quote_usdc: Decimal = Decimal("100")
    fee_per_side_pct: Decimal = Decimal("0.1")
    slippage_per_side_pct: Decimal = Decimal("0.05")
    interval_ms: int = 900_000

    def __post_init__(self):
        for name in ("initial_balance_usdc", "order_quote_usdc"):
            object.__setattr__(self, name, _decimal(getattr(self, name), name))
        for name in ("fee_per_side_pct", "slippage_per_side_pct"):
            value = _decimal(getattr(self, name), name, allow_zero=True)
            if value >= 10:
                raise ValueError(f"{name} must be below 10 percent")
            object.__setattr__(self, name, value)
        if isinstance(self.interval_ms, bool) or not isinstance(self.interval_ms, int) or self.interval_ms <= 0:
            raise ValueError("interval_ms must be a positive integer")


@dataclass(frozen=True)
class BacktestTrade:
    instrument: str
    signal_entry_candle_ts: int
    entry_timestamp_ms: int
    exit_timestamp_ms: int
    entry_price: Decimal
    exit_price: Decimal
    quantity: Decimal
    entry_fee_usdc: Decimal
    exit_fee_usdc: Decimal
    net_pnl_usdc: Decimal
    return_pct: Decimal
    exit_reason: str
    holding_candles: int


@dataclass(frozen=True)
class BacktestResult:
    instrument: str
    candles_tested: int
    trades: tuple[BacktestTrade, ...]
    initial_balance_usdc: Decimal
    final_equity_usdc: Decimal
    net_profit_usdc: Decimal
    win_rate_pct: Decimal
    profit_factor: Decimal | None
    max_drawdown_pct: Decimal
    expectancy_usdc: Decimal
    open_position_quantity: Decimal
    pending_action: str
    blocked_entries: int
    equity_curve: tuple[dict, ...]


@dataclass
class _Position:
    signal_ts: int
    entry_ts: int
    entry_price: Decimal
    quantity: Decimal
    entry_fee: Decimal
    total_cost: Decimal
    entry_index: int
    exit_state: ExitState


class ApexBacktest:
    """Replay one pair using confirmed OHLC, next-open entries and ExitManager stops."""

    def __init__(
        self,
        *,
        instrument: str,
        strategy_settings: Apex612Settings | None = None,
        exit_settings: ExitSettings | None = None,
        config: BacktestConfig | None = None,
        strategy_factory: Callable | None = None,
    ):
        pair = str(instrument or "").strip().upper()
        if pair.count("-") != 1 or not pair.endswith("-USDC"):
            raise ValueError("Backtest accepts only USDC-quoted SPOT instruments")
        self.instrument = pair
        self.strategy_settings = strategy_settings or Apex612Settings()
        self.strategy_settings.validate()
        self.exit_settings = exit_settings or ExitSettings()
        self.config = config or BacktestConfig()
        self.strategy_factory = strategy_factory

    def _validate_candles(self, candles) -> list[list[str]]:
        if not isinstance(candles, (list, tuple)) or len(candles) < 100:
            raise ValueError("At least 100 confirmed candles are required for APEX RSI warm-up")
        result = []
        previous_ts = None
        for row in candles:
            if not isinstance(row, (list, tuple)) or len(row) < 9:
                raise ValueError("Historical candle row is malformed")
            try:
                ts = int(str(row[0]))
                o, h, low, close = (Decimal(str(row[i])) for i in (1, 2, 3, 4))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError("Historical candle contains invalid OHLC values") from exc
            if (ts <= 0 or str(ts) != str(row[0])
                    or any(not v.is_finite() or v <= 0 for v in (o, h, low, close))
                    or h < max(o, low, close) or low > min(o, h, close)
                    or str(row[8]) != "1"):
                raise ValueError("Backtest requires valid, confirmed OHLC candles")
            if previous_ts is not None and ts - previous_ts != self.config.interval_ms:
                raise ValueError("Historical candles contain a gap, duplicate or out-of-order timestamp")
            previous_ts = ts
            result.append([str(value) for value in row])
        return result

    def run(self, candles) -> BacktestResult:
        rows = self._validate_candles(candles)
        clock = {"now": rows[0] and int(rows[0][0]) / 1000.0}
        def candle_reader(_symbol, _timeframe, _limit):
            return {"code": "0", "data": list(reversed(rows[max(0, current_index - 299):current_index + 1]))}

        if self.strategy_factory is None:
            strategy = Apex612Strategy(
                candle_reader, self.strategy_settings, runtime_store=None,
                clock=lambda: clock["now"],
            )
        else:
            strategy = self.strategy_factory(candle_reader, lambda: clock["now"])
        exits = ExitManager(self.exit_settings)
        fee_rate = self.config.fee_per_side_pct / Decimal("100")
        slippage_rate = self.config.slippage_per_side_pct / Decimal("100")
        cash = self.config.initial_balance_usdc
        position = None
        pending = None
        trades = []
        equity_curve = []
        blocked_entries = 0
        peak_equity = cash
        max_drawdown = Decimal("0")
        current_index = 0

        for current_index, row in enumerate(rows):
            ts = int(row[0])
            open_price, high, low, close = (Decimal(row[i]) for i in (1, 2, 3, 4))
            clock["now"] = (ts + self.config.interval_ms) / 1000.0

            if pending is not None:
                action, signal_ts = pending
                pending = None
                if action == "BUY" and position is None:
                    fill_price = open_price * (Decimal("1") + slippage_rate)
                    notional = min(
                        self.config.order_quote_usdc,
                        cash / (Decimal("1") + fee_rate),
                    )
                    if notional > 0:
                        quantity = notional / fill_price
                        entry_fee = notional * fee_rate
                        total_cost = notional + entry_fee
                        candle_payload = {
                            "code": "0",
                            "data": list(reversed(rows[max(0, current_index - 299):current_index + 1])),
                        }
                        stop = exits.initial_stop_price(
                            entry_price=fill_price,
                            candle_payload=candle_payload,
                            entry_timestamp_ms=ts,
                            candle_type=self.strategy_settings.candle_type,
                        )
                        if stop > 0 and stop < fill_price:
                            previous_candle = ((ts - 1) // self.config.interval_ms) * self.config.interval_ms
                            if previous_candle <= 0:
                                blocked_entries += 1
                            else:
                                cash -= total_cost
                                position = _Position(
                                    signal_ts, ts, fill_price, quantity, entry_fee,
                                    total_cost, current_index,
                                    ExitState(
                                        instrument=self.instrument,
                                        entry_price=fill_price,
                                        peak_price=fill_price,
                                        active_stop_price=stop,
                                        last_candle_ts=previous_candle,
                                        strategy_id="apex_612_rsi",
                                    ),
                                )
                                clock["now"] = ts / 1000.0
                                strategy.mark_buy(self.instrument, str(signal_ts))
                        else:
                            blocked_entries += 1
                elif action == "SELL" and position is not None:
                    fill_price = open_price * (Decimal("1") - slippage_rate)
                    trades.append(self._close_position(
                        self.instrument, position, fill_price, ts, current_index, fee_rate,
                        "APEX RSI SELL (next candle open)",
                    ))
                    cash += trades[-1].quantity * fill_price - trades[-1].exit_fee_usdc
                    position = None
                    clock["now"] = ts / 1000.0
                    strategy.mark_sell(self.instrument, str(signal_ts))

            if position is not None:
                candle = {
                    "timestamp_ms": ts, "open": open_price, "high": high,
                    "low": low, "close": close, "confirmed": True,
                }
                decision = exits.evaluate(
                    instrument=self.instrument, entry_price=position.entry_price,
                    quantity=position.quantity, candle=candle,
                    state=position.exit_state, strategy_id="apex_612_rsi",
                )
                position.exit_state = decision.state
                if decision.should_exit:
                    stop = decision.stop_price
                    raw_fill = min(open_price, stop) if open_price <= stop else stop
                    fill_price = raw_fill * (Decimal("1") - slippage_rate)
                    trades.append(self._close_position(
                        self.instrument, position, fill_price, ts, current_index, fee_rate,
                        decision.reason,
                    ))
                    cash += trades[-1].quantity * fill_price - trades[-1].exit_fee_usdc
                    position = None
                    clock["now"] = (ts + self.config.interval_ms) / 1000.0
                    strategy.mark_sell(self.instrument, str(ts))

            clock["now"] = (ts + self.config.interval_ms) / 1000.0
            signal = strategy.evaluate(self.instrument, "15m")
            signal_ts = int(signal.get("signal_candle_ts") or 0)
            if signal.get("signal_candle_confirmed") is True and signal_ts == ts:
                if position is None and pending is None and signal.get("buy") is True:
                    pending = ("BUY", signal_ts)
                elif position is not None and pending is None and signal.get("sell") is True:
                    pending = ("SELL", signal_ts)

            marked_equity = cash
            if position is not None:
                liquidation = close * (Decimal("1") - slippage_rate)
                marked_equity += position.quantity * liquidation * (Decimal("1") - fee_rate)
            equity_curve.append({"timestamp_ms": ts, "equity_usdc": marked_equity})
            peak_equity = max(peak_equity, marked_equity)
            if peak_equity > 0:
                drawdown = (peak_equity - marked_equity) / peak_equity * Decimal("100")
                max_drawdown = max(max_drawdown, drawdown)

        final_equity = cash
        open_qty = Decimal("0")
        if position is not None:
            final_price = Decimal(rows[-1][4]) * (Decimal("1") - slippage_rate)
            final_equity += position.quantity * final_price * (Decimal("1") - fee_rate)
            open_qty = position.quantity

        wins = [trade for trade in trades if trade.net_pnl_usdc > 0]
        losses = [trade for trade in trades if trade.net_pnl_usdc < 0]
        gross_profit = sum((trade.net_pnl_usdc for trade in wins), Decimal("0"))
        gross_loss = -sum((trade.net_pnl_usdc for trade in losses), Decimal("0"))
        total_pnl = final_equity - self.config.initial_balance_usdc
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
        win_rate = Decimal(len(wins)) / Decimal(len(trades)) * Decimal("100") if trades else Decimal("0")
        expectancy = sum((trade.net_pnl_usdc for trade in trades), Decimal("0")) / Decimal(len(trades)) if trades else Decimal("0")
        return BacktestResult(
            instrument=self.instrument, candles_tested=len(rows), trades=tuple(trades),
            initial_balance_usdc=self.config.initial_balance_usdc,
            final_equity_usdc=final_equity, net_profit_usdc=total_pnl,
            win_rate_pct=win_rate, profit_factor=profit_factor,
            max_drawdown_pct=max_drawdown, expectancy_usdc=expectancy,
            open_position_quantity=open_qty,
            pending_action=pending[0] if pending else "",
            blocked_entries=blocked_entries, equity_curve=tuple(equity_curve),
        )

    @staticmethod
    def _close_position(instrument, position, exit_price, exit_ts, exit_index, fee_rate, reason):
        gross_exit = position.quantity * exit_price
        exit_fee = gross_exit * fee_rate
        net_pnl = gross_exit - exit_fee - position.total_cost
        return BacktestTrade(
            instrument=instrument, signal_entry_candle_ts=position.signal_ts,
            entry_timestamp_ms=position.entry_ts, exit_timestamp_ms=exit_ts,
            entry_price=position.entry_price, exit_price=exit_price,
            quantity=position.quantity, entry_fee_usdc=position.entry_fee,
            exit_fee_usdc=exit_fee, net_pnl_usdc=net_pnl,
            return_pct=net_pnl / position.total_cost * Decimal("100"),
            exit_reason=reason, holding_candles=exit_index - position.entry_index + 1,
        )
