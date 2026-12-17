"""Synchronized multi-instrument APEX 6.12 portfolio replay; simulation only."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from botko_engine.backtest import ApexBacktest, BacktestTrade
from botko_engine.exit_manager import ExitManager, ExitSettings, ExitState
from botko_engine.risk import RiskLimits, RiskManager
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy


@dataclass(frozen=True)
class PortfolioBacktestConfig:
    initial_balance_usdc: Decimal = Decimal("1000")
    max_order_usdc: Decimal = Decimal("100")
    max_position_usdc: Decimal = Decimal("250")
    max_total_exposure_usdc: Decimal = Decimal("1000")
    max_open_positions: int = 4
    risk_per_trade_pct: Decimal = Decimal("1")
    usdc_reserve_pct: Decimal = Decimal("1")
    fee_per_side_pct: Decimal = Decimal("0.1")
    slippage_per_side_pct: Decimal = Decimal("0.05")
    interval_ms: int = 900_000

    def __post_init__(self):
        fields = ("initial_balance_usdc", "max_order_usdc", "max_position_usdc",
                  "max_total_exposure_usdc", "risk_per_trade_pct", "usdc_reserve_pct",
                  "fee_per_side_pct", "slippage_per_side_pct")
        for name in fields:
            value = Decimal(str(getattr(self, name)))
            if not value.is_finite() or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
            if name in fields[:4] and value <= 0:
                raise ValueError(f"{name} must be positive")
            object.__setattr__(self, name, value)
        if self.max_order_usdc > self.max_position_usdc or self.max_position_usdc > self.max_total_exposure_usdc:
            raise ValueError("Order, position and portfolio limits are inconsistent")
        if isinstance(self.max_open_positions, bool) or not 1 <= int(self.max_open_positions) <= 10:
            raise ValueError("max_open_positions must be between 1 and 10")
        object.__setattr__(self, "max_open_positions", int(self.max_open_positions))
        if self.risk_per_trade_pct > 100 or self.usdc_reserve_pct >= 100:
            raise ValueError("Risk percentages are outside their valid range")
        if self.fee_per_side_pct >= 10 or self.slippage_per_side_pct >= 10:
            raise ValueError("Fee and slippage must each be below 10 percent")
        if isinstance(self.interval_ms, bool) or not isinstance(self.interval_ms, int) or self.interval_ms <= 0:
            raise ValueError("interval_ms must be a positive integer")


@dataclass(frozen=True)
class PortfolioBacktestResult:
    instruments: tuple[str, ...]
    candles_per_instrument: int
    trades: tuple[BacktestTrade, ...]
    initial_balance_usdc: Decimal
    final_equity_usdc: Decimal
    net_profit_usdc: Decimal
    win_rate_pct: Decimal
    profit_factor: Decimal | None
    max_drawdown_pct: Decimal
    expectancy_usdc: Decimal
    open_positions: tuple[dict, ...]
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


class ApexPortfolioBacktest:
    """Replay synchronized USDC spot pairs against one shared cash balance."""

    def __init__(self, *, strategy_settings: Apex612Settings | None = None,
                 exit_settings: ExitSettings | None = None,
                 config: PortfolioBacktestConfig | None = None,
                 strategy_factory: Callable | None = None,
                 lot_sizes: dict | None = None, min_sizes: dict | None = None,
                 min_notionals: dict | None = None):
        self.strategy_settings = strategy_settings or Apex612Settings()
        self.strategy_settings.validate()
        self.exit_settings = exit_settings or ExitSettings()
        self.config = config or PortfolioBacktestConfig()
        self.strategy_factory = strategy_factory
        self.lot_sizes = {str(k).upper(): str(v) for k, v in (lot_sizes or {}).items()}
        self.min_sizes = {str(k).upper(): str(v) for k, v in (min_sizes or {}).items()}
        self.min_notionals = {str(k).upper(): str(v) for k, v in (min_notionals or {}).items()}

    def _validate(self, histories):
        if not isinstance(histories, dict) or not histories or len(histories) > 100:
            raise ValueError("Provide between 1 and 100 instrument histories")
        result = {}
        for raw, rows in histories.items():
            pair = str(raw or "").strip().upper()
            if pair.count("-") != 1 or not pair.endswith("-USDC") or pair in result:
                raise ValueError("Only unique USDC-quoted SPOT instruments are accepted")
            validator = ApexBacktest(instrument=pair, strategy_settings=self.strategy_settings,
                                     exit_settings=self.exit_settings)
            result[pair] = validator._validate_candles(rows)
        # Preserve the caller's order (the CLI accepts the scanner-ranked
        # instrument list); it is the deterministic tie-break for same-bar BUYs.
        pairs = list(result)
        lengths = {len(result[p]) for p in pairs}
        if len(lengths) != 1:
            raise ValueError("All instruments must have the same number of synchronized candles")
        reference = [int(r[0]) for r in result[pairs[0]]]
        for pair in pairs[1:]:
            if [int(r[0]) for r in result[pair]] != reference:
                raise ValueError("Instrument histories are not timestamp-aligned")
        return {p: result[p] for p in pairs}

    def run(self, histories) -> PortfolioBacktestResult:
        data = self._validate(histories)
        pairs = tuple(data)
        n = len(data[pairs[0]])
        indexes = {p: 0 for p in pairs}
        clock = {"now": int(data[pairs[0]][0][0]) / 1000.0}
        strategies = {}
        for pair in pairs:
            def reader(_symbol, _tf, _limit, instrument=pair):
                rows = data[instrument]
                i = indexes[instrument]
                return {"code": "0", "data": list(reversed(rows[max(0, i - 299):i + 1]))}
            strategies[pair] = (
                Apex612Strategy(reader, self.strategy_settings, runtime_store=None,
                                clock=lambda: clock["now"])
                if self.strategy_factory is None
                else self.strategy_factory(reader, lambda: clock["now"])
            )

        cfg = self.config
        risk = RiskManager(RiskLimits(
            max_order_usdc=cfg.max_order_usdc, max_position_usdc=cfg.max_position_usdc,
            max_total_exposure_usdc=cfg.max_total_exposure_usdc,
            max_open_positions=cfg.max_open_positions, risk_per_trade_pct=cfg.risk_per_trade_pct,
            usdc_reserve_pct=cfg.usdc_reserve_pct))
        exits = ExitManager(self.exit_settings)
        fee, slip = cfg.fee_per_side_pct / 100, cfg.slippage_per_side_pct / 100
        cash, positions, pending, trades = cfg.initial_balance_usdc, {}, {}, []
        curve, blocked, peak, max_dd = [], 0, cfg.initial_balance_usdc, Decimal("0")

        for i in range(n):
            ts = int(data[pairs[0]][i][0])
            # A simulated fill occurs at the candle open. Keep the strategy
            # clock at that instant while recording BUY/SELL state; advance it
            # to the confirmed close only before evaluating this candle's signal.
            clock["now"] = ts / 1000.0
            op = {p: Decimal(data[p][i][1]) for p in pairs}
            hi = {p: Decimal(data[p][i][2]) for p in pairs}
            lo = {p: Decimal(data[p][i][3]) for p in pairs}
            cl = {p: Decimal(data[p][i][4]) for p in pairs}

            # Prior confirmed RSI SELLs fill at this candle's open.
            for p in pairs:
                if pending.get(p, (None,))[0] == "SELL" and p in positions:
                    pos = positions.pop(p)
                    fill = op[p] * (1 - slip)
                    trade = ApexBacktest._close_position(p, pos, fill, ts, i, fee,
                                                         "APEX RSI SELL (next candle open)")
                    trades.append(trade)
                    cash += trade.quantity * fill - trade.exit_fee_usdc
                    strategies[p].mark_sell(p, str(pending[p][1]))

            # Existing protective stops are checked before this candle's high can lift them.
            for p in pairs:
                if p not in positions:
                    continue
                pos = positions[p]
                decision = exits.evaluate(
                    instrument=p, entry_price=pos.entry_price, quantity=pos.quantity,
                    candle={"timestamp_ms": ts, "open": op[p], "high": hi[p],
                            "low": lo[p], "close": cl[p], "confirmed": True},
                    state=pos.exit_state, strategy_id="apex_612_rsi")
                pos.exit_state = decision.state
                if decision.should_exit:
                    raw = min(op[p], decision.stop_price) if op[p] <= decision.stop_price else decision.stop_price
                    fill = raw * (1 - slip)
                    trade = ApexBacktest._close_position(p, pos, fill, ts, i, fee, decision.reason)
                    trades.append(trade)
                    cash += trade.quantity * fill - trade.exit_fee_usdc
                    del positions[p]
                    strategies[p].mark_sell(p, str(ts))

            # BUYs from the previous close compete deterministically for shared capital.
            for p in (x for x in pairs if pending.get(x, (None,))[0] == "BUY" and x not in positions):
                signal_ts = pending[p][1]
                fill = op[p] * (1 + slip)
                stop = exits.initial_stop_price(
                    entry_price=fill,
                    candle_payload={"code": "0", "data": list(reversed(data[p][max(0, i - 299):i + 1]))},
                    entry_timestamp_ms=ts, candle_type=self.strategy_settings.candle_type)
                if stop <= 0 or stop >= fill:
                    blocked += 1
                    continue
                exposure = sum((pos.quantity * op[name] for name, pos in positions.items()), Decimal("0"))
                equity = cash + exposure
                decision = risk.assess_buy(
                    instrument=p, available_usdc=cash, equity_usdc=max(equity, Decimal("0.00000001")),
                    entry_price=fill, stop_price=stop, current_position_usdc=0,
                    total_exposure_usdc=exposure, open_positions=len(positions),
                    lot_size=self.lot_sizes.get(p, "0.00000001"),
                    min_size=self.min_sizes.get(p, "0.00000001"),
                    min_notional_usdc=self.min_notionals.get(p, "0"))
                if not decision.approved:
                    blocked += 1
                    continue
                notional = decision.quantity * fill
                entry_fee = notional * fee
                cost = notional + entry_fee
                if cost > cash or ts - cfg.interval_ms <= 0:
                    blocked += 1
                    continue
                cash -= cost
                positions[p] = _Position(
                    signal_ts, ts, fill, decision.quantity, entry_fee, cost, i,
                    ExitState(instrument=p, entry_price=fill, peak_price=fill,
                              active_stop_price=stop, last_candle_ts=ts - cfg.interval_ms,
                              strategy_id="apex_612_rsi"))
                strategies[p].mark_buy(p, str(signal_ts))

            pending = {}
            # Signals are known only after this candle has closed.
            clock["now"] = (ts + cfg.interval_ms) / 1000.0
            # Evaluate confirmed closes; any resulting action can fill only next bar.
            for p in pairs:
                indexes[p] = i
                signal = strategies[p].evaluate(p, "15m")
                signal_ts = int(signal.get("signal_candle_ts") or 0)
                if signal.get("signal_candle_confirmed") is not True or signal_ts != ts:
                    continue
                if p not in positions and signal.get("buy") is True:
                    pending[p] = ("BUY", signal_ts)
                elif p in positions and signal.get("sell") is True:
                    pending[p] = ("SELL", signal_ts)

            marked = cash + sum((pos.quantity * cl[p] * (1 - slip) * (1 - fee)
                                 for p, pos in positions.items()), Decimal("0"))
            curve.append({"timestamp_ms": ts, "equity_usdc": marked})
            peak = max(peak, marked)
            if peak:
                max_dd = max(max_dd, (peak - marked) / peak * 100)

        final = cash + sum((pos.quantity * Decimal(data[p][-1][4]) * (1 - slip) * (1 - fee)
                            for p, pos in positions.items()), Decimal("0"))
        wins = [t for t in trades if t.net_pnl_usdc > 0]
        losses = [t for t in trades if t.net_pnl_usdc < 0]
        gross_win = sum((t.net_pnl_usdc for t in wins), Decimal("0"))
        gross_loss = -sum((t.net_pnl_usdc for t in losses), Decimal("0"))
        return PortfolioBacktestResult(
            instruments=pairs, candles_per_instrument=n, trades=tuple(trades),
            initial_balance_usdc=cfg.initial_balance_usdc, final_equity_usdc=final,
            net_profit_usdc=final - cfg.initial_balance_usdc,
            win_rate_pct=(Decimal(len(wins)) / len(trades) * 100 if trades else Decimal("0")),
            profit_factor=(gross_win / gross_loss if gross_loss else None),
            max_drawdown_pct=max_dd,
            expectancy_usdc=(sum((t.net_pnl_usdc for t in trades), Decimal("0")) / len(trades)
                             if trades else Decimal("0")),
            open_positions=tuple({"instrument": p, "quantity": pos.quantity,
                                  "entry_price": pos.entry_price,
                                  "entry_timestamp_ms": pos.entry_ts,
                                  "marked_value_usdc": pos.quantity * Decimal(data[p][-1][4])}
                                 for p, pos in sorted(positions.items())),
            blocked_entries=blocked, equity_curve=tuple(curve))
