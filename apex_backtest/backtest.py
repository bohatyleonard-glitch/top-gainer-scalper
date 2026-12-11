"""Historical APEX RSI/HMA backtest engine.

This module is deliberately independent of main.py and never sends orders.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from collections import defaultdict
from typing import Any
import math
import statistics

from okx_data import fetch_history_candles

DEFAULT_SYMBOLS = [
    "SOL-USDC", "SUI-USDC", "DOGE-USDC", "ADA-USDC",
    "AVAX-USDC", "LINK-USDC", "TON-USDC", "NEAR-USDC",
    "APT-USDC", "TRX-USDC", "LTC-USDC",
    "AAVE-USDC", "UNI-USDC", "POL-USDC", "TIA-USDC", "PUMP-USDC",
]
EXCLUDED = {
    "BTC-USDC", "ETH-USDC", "USDT-USDC", "DAI-USDC", "FDUSD-USDC",
    "ZEC-USDC", "ENA-USDC", "LIT-USDC", "CT-USDC", "XMSTR-USDC",
    "XSOXL-USDC", "XANT-USDC", "HYPE-USDC", "TAO-USDC", "XRP-USDC",
    "XNVDA-USDC", "RENDER-USDC", "XVID-USDC", "PEPE-USDC", "XSKHY-USDC",
}

@dataclass
class Trade:
    symbol: str
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    quantity: float
    invested: float
    buy_zone: str
    exit_reason: str
    gross_pnl: float
    fees: float
    net_pnl: float
    net_pct: float
    be_activated: bool
    ttp_activated: bool
    ambiguous_bar: bool

@dataclass
class Position:
    symbol: str
    entry_ts: int
    entry_price: float
    quantity: float
    invested: float
    entry_fee: float
    buy_zone: str
    stop: float
    highest: float
    be_active: bool = False
    ttp_active: bool = False
    ambiguous: bool = False

def _wma(values: list[float | None], length: int) -> list[float | None]:
    n = len(values)
    length = max(1, int(length))
    out: list[float | None] = [None] * n
    denom = length * (length + 1) / 2
    for i in range(length - 1, n):
        window = values[i - length + 1:i + 1]
        if any(v is None for v in window):
            continue
        out[i] = sum(float(v) * (j + 1) for j, v in enumerate(window)) / denom
    return out

def _hma(values: list[float], length: int) -> list[float | None]:
    half = max(1, math.floor(length / 2))
    root = max(1, round(math.sqrt(length)))
    a, b = _wma(values, half), _wma(values, length)
    diff = [(2 * x - y) if x is not None and y is not None else None for x, y in zip(a, b)]
    return _wma(diff, root)

def _rsi(values: list[float], length: int = 14) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if n <= length:
        return out
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        delta = values[i] - values[i - 1]
        gains[i] = max(delta, 0.0)
        losses[i] = max(-delta, 0.0)
    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    out[length] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss))
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        out[i] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss))
    return out

def _prepare(candles: list[list], symbol: str) -> dict[str, Any]:
    rows = []
    for c in candles:
        if len(c) < 9 or str(c[8]) != "1":
            continue
        try:
            rows.append({
                "ts": int(c[0]), "open": float(c[1]), "high": float(c[2]),
                "low": float(c[3]), "close": float(c[4]),
            })
        except (ValueError, TypeError):
            continue
    rows.sort(key=lambda x: x["ts"])
    closes = [r["close"] for r in rows]
    rsi = _rsi(closes, 14)
    hma = _hma(closes, 65)
    hma_green = [False] * len(rows)
    for i in range(1, len(rows)):
        if hma[i] is not None and hma[i - 1] is not None:
            # Source HMA RSI filter: current HMA rising AND close >= HMA.
            hma_green[i] = hma[i] > hma[i - 1] and closes[i] >= hma[i]
    buy = [None] * len(rows)
    sell = [False] * len(rows)
    levels = [(30.0, "BUY1"), (40.0, "BUY2"), (50.0, "BUY3")]
    for i in range(1, len(rows)):
        if rsi[i] is None or rsi[i - 1] is None:
            continue
        crossed = [(level, name) for level, name in levels if rsi[i - 1] <= level and rsi[i] > level]
        if crossed and hma_green[i]:
            buy[i] = crossed[0][1]
        sell[i] = rsi[i - 1] >= 60.0 and rsi[i] < 60.0
    return {"rows": rows, "buy": buy, "sell": sell, "rsi": rsi}

def _fmt_ts(ts: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

def _close_position(pos: Position, ts: int, raw_exit: float, reason: str, fee_rate: float,
                    slippage: float, be_variant: bool) -> Trade:
    exit_price = raw_exit * (1.0 - slippage)
    proceeds = pos.quantity * exit_price
    exit_fee = proceeds * fee_rate
    gross = pos.quantity * (exit_price - pos.entry_price)
    fees = pos.entry_fee + exit_fee
    net = gross - fees
    net_pct = (net / pos.invested * 100.0) if pos.invested else 0.0
    return Trade(
        symbol=pos.symbol, entry_time=_fmt_ts(pos.entry_ts), exit_time=_fmt_ts(ts),
        entry_price=pos.entry_price, exit_price=exit_price, quantity=pos.quantity,
        invested=pos.invested, buy_zone=pos.buy_zone, exit_reason=reason,
        gross_pnl=gross, fees=fees, net_pnl=net, net_pct=net_pct,
        be_activated=pos.be_active, ttp_activated=pos.ttp_active,
        ambiguous_bar=pos.ambiguous,
    )

def run_backtest(data: dict[str, dict], initial_capital: float = 1000.0,
                 be_variant: bool = False, fee_pct: float = 0.10,
                 slippage_pct: float = 0.05) -> dict[str, Any]:
    """Run a portfolio-wide, chronological 15m simulation."""
    fee_rate = fee_pct / 100.0
    slip = slippage_pct / 100.0
    cash = float(initial_capital)
    max_positions = 4
    budget_cap = 1000.0
    cooldown_ms = 15 * 60 * 1000
    last_exit: dict[str, int] = {}
    awaiting_fresh: dict[str, bool] = {}
    saw_rsi_reset: dict[str, bool] = defaultdict(bool)
    positions: dict[str, Position] = {}
    trades: list[Trade] = []
    events: dict[int, list[tuple[int, str, int]]] = defaultdict(list)
    symbol_order = {s: i for i, s in enumerate(data)}
    for sym, obj in data.items():
        for i, row in enumerate(obj["rows"]):
            events[row["ts"]].append((symbol_order[sym], sym, i))

    ambiguous_bars = 0
    for ts in sorted(events):
        batch = sorted(events[ts])
        # First process exits and protection for positions already open.
        for _, sym, i in batch:
            if sym not in positions:
                continue
            row = data[sym]["rows"][i]
            pos = positions[sym]
            o, h, l = row["open"], row["high"], row["low"]
            # A SELL signal confirmed on the previous candle is executed at this open.
            if getattr(pos, "pending_sell", False):
                trade = _close_position(pos, ts, o, "RSI SELL <60", fee_rate, slip, be_variant)
                trades.append(trade); cash += pos.quantity * trade.exit_price - (pos.quantity * trade.exit_price * fee_rate)
                last_exit[sym] = ts; awaiting_fresh[sym] = True; saw_rsi_reset[sym] = False
                del positions[sym]
                continue

            # A gap through an already active stop is filled at the open.
            if pos.stop > 0 and o <= pos.stop:
                trade = _close_position(pos, ts, o, "STOP/GAP", fee_rate, slip, be_variant)
                trades.append(trade); cash += pos.quantity * trade.exit_price - (pos.quantity * trade.exit_price * fee_rate)
                last_exit[sym] = ts; awaiting_fresh[sym] = True; saw_rsi_reset[sym] = False
                del positions[sym]
                continue

            old_stop = pos.stop
            pos.highest = max(pos.highest, h)
            new_stop = old_stop
            # Existing APEX TTP: activate at +1.00%, then lock max(+1%, high-water minus 0.35%).
            if pos.highest >= pos.entry_price * 1.01:
                pos.ttp_active = True
                new_stop = max(new_stop, pos.entry_price * 1.01,
                               pos.highest * (1.0 - 0.0035))
            # Agreed comparison scenario: trigger +0.60%, protect +0.45% gross.
            if be_variant and not pos.be_active and pos.highest >= pos.entry_price * 1.006:
                pos.be_active = True
            if be_variant and pos.be_active:
                new_stop = max(new_stop, pos.entry_price * 1.0045)
            # Original hard SL is the initial floor until TTP/BE supersedes it.
            pos.stop = max(new_stop, pos.entry_price * 0.988)

            stop_hit = pos.stop > 0 and l <= pos.stop
            if stop_hit:
                # If both the old stop and a newly raised stop lie inside this candle,
                # OHLC cannot identify the order. Choose the less favourable old stop
                # where it could have been hit first; otherwise use the raised stop.
                if (pos.ttp_active or pos.be_active) and old_stop > 0 and l <= old_stop:
                    fill = old_stop
                    ambiguous = h >= pos.entry_price * (1.006 if be_variant else 1.01)
                else:
                    fill = pos.stop
                    ambiguous = (pos.ttp_active or pos.be_active) and h > o and l < pos.stop
                if ambiguous:
                    pos.ambiguous = True
                    ambiguous_bars += 1
                reason = "TTP" if pos.ttp_active and pos.stop >= pos.entry_price * 1.01 else ("BE +0.45%" if pos.be_active and pos.stop >= pos.entry_price * 1.0045 else "SL -1.20%")
                trade = _close_position(pos, ts, fill, reason, fee_rate, slip, be_variant)
                trades.append(trade); cash += pos.quantity * trade.exit_price - (pos.quantity * trade.exit_price * fee_rate)
                last_exit[sym] = ts; awaiting_fresh[sym] = True; saw_rsi_reset[sym] = False
                del positions[sym]
                continue

            # Signal is confirmed at this candle close; fill only at the next candle open.
            if data[sym]["sell"][i]:
                pos.__dict__["pending_sell"] = True

        # Fresh BUYs are filled at this candle open when the previous candle crossed.
        for _, sym, i in batch:
            if sym in positions:
                continue
            obj = data[sym]
            if i == 0 or obj["buy"][i - 1] is None:
                # Track whether RSI returned to/below highest buy level after an exit.
                if i > 0 and obj["rsi"][i] is not None and obj["rsi"][i] <= 50.0:
                    saw_rsi_reset[sym] = True
                continue
            # Source APEX marks the fresh-buy reset when current OR previous RSI is <= the highest BUY level.
            if i > 0 and ((obj["rsi"][i] is not None and obj["rsi"][i] <= 50.0) or
                          (obj["rsi"][i - 1] is not None and obj["rsi"][i - 1] <= 50.0)):
                saw_rsi_reset[sym] = True
            if sym in last_exit:
                if ts - last_exit[sym] < cooldown_ms:
                    continue
                if awaiting_fresh.get(sym, False) and not saw_rsi_reset.get(sym, False):
                    continue
            if len(positions) >= max_positions:
                continue
            # Source sizing: 98% of one quarter of free capital, capped at 1,000 USDC.
            budget = min((cash / max_positions) * 0.98, budget_cap)
            if budget < 5.0:
                continue
            raw_entry = data[sym]["rows"][i]["open"]
            entry = raw_entry * (1.0 + slip)
            qty = budget / entry
            entry_fee = budget * fee_rate
            pos = Position(
                symbol=sym, entry_ts=ts, entry_price=entry, quantity=qty,
                invested=budget, entry_fee=entry_fee, buy_zone=obj["buy"][i - 1],
                stop=entry * 0.988, highest=entry,
            )
            positions[sym] = pos
            cash -= budget + entry_fee
            awaiting_fresh[sym] = False
            saw_rsi_reset[sym] = False

            # The position is live from this candle's open, so its remaining OHLC range
            # must be checked too (otherwise same-candle initial stops would be missed).
            entry_row = obj["rows"][i]
            old_entry_stop = pos.stop
            pos.highest = max(pos.highest, entry_row["high"])
            if pos.highest >= pos.entry_price * 1.01:
                pos.ttp_active = True
                pos.stop = max(pos.stop, pos.entry_price * 1.01, pos.highest * (1.0 - 0.0035))
            if be_variant and pos.highest >= pos.entry_price * 1.006:
                pos.be_active = True
                pos.stop = max(pos.stop, pos.entry_price * 1.0045)
            if entry_row["low"] <= pos.stop:
                # If both the original SL and a newly raised stop are within this
                # candle, choose the lower/original stop as the conservative fill.
                fill = old_entry_stop if entry_row["low"] <= old_entry_stop else pos.stop
                ambiguous = pos.stop > old_entry_stop and entry_row["low"] <= pos.stop
                if ambiguous:
                    pos.ambiguous = True
                    ambiguous_bars += 1
                reason = "TTP" if pos.ttp_active and fill >= pos.entry_price * 1.01 else (
                    "BE +0.45%" if pos.be_active and fill >= pos.entry_price * 1.0045 else "SL -1.20%")
                trade = _close_position(pos, ts, fill, reason, fee_rate, slip, be_variant)
                trades.append(trade)
                cash += pos.quantity * trade.exit_price - (pos.quantity * trade.exit_price * fee_rate)
                last_exit[sym] = ts
                awaiting_fresh[sym] = True
                saw_rsi_reset[sym] = False
                del positions[sym]
            elif obj["sell"][i]:
                # A confirmed sell at this candle close exits at the next candle open.
                pos.__dict__["pending_sell"] = True

    # Close remaining positions at the last available close for transparent mark-to-market.
    for sym, pos in list(positions.items()):
        last = data[sym]["rows"][-1]
        trade = _close_position(pos, last["ts"], last["close"], "OPEN AT END", fee_rate, slip, be_variant)
        trades.append(trade)
        cash += pos.quantity * trade.exit_price - (pos.quantity * trade.exit_price * fee_rate)

    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl < 0]
    net_total = sum(t.net_pnl for t in trades)
    gross_total = sum(t.gross_pnl for t in trades)
    fees_total = sum(t.fees for t in trades)
    days = max(1.0, (max((r["ts"] for d in data.values() for r in d["rows"]), default=0) -
                     min((r["ts"] for d in data.values() for r in d["rows"]), default=0)) / 86_400_000)
    daily_counts = defaultdict(int)
    for t in trades:
        daily_counts[t.exit_time[:10]] += 1
    daily_values = list(daily_counts.values())
    gross_profit = sum(t.net_pnl for t in wins)
    gross_loss = abs(sum(t.net_pnl for t in losses))
    profit_factor = gross_profit / gross_loss if gross_loss else None
    return {
        "variant": "BE +0.60% / stop +0.45%" if be_variant else "BE OFF",
        "initial_capital": round(initial_capital, 2),
        "final_capital": round(initial_capital + net_total, 2),
        "net_pnl": round(net_total, 2),
        "net_return_pct": round(net_total / initial_capital * 100.0, 3) if initial_capital else 0.0,
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100.0, 2) if trades else 0.0,
        "average_trades_per_day": round(len(trades) / days, 2),
        "average_daily_closures_active_days": round(statistics.mean(daily_values), 2) if daily_values else 0.0,
        "profit_factor": round(profit_factor, 3) if profit_factor is not None else None,
        "gross_pnl": round(gross_total, 2),
        "fees": round(fees_total, 2),
        "ambiguous_bars": ambiguous_bars,
        "trades_detail": [asdict(t) for t in sorted(trades, key=lambda x: x.exit_time)],
        "days": round(days, 1),
    }

def execute_backtest(days: int = 90, symbols: list[str] | None = None,
                     initial_capital: float = 1000.0, fee_pct: float = 0.10,
                     slippage_pct: float = 0.05) -> dict[str, Any]:
    symbols = symbols or DEFAULT_SYMBOLS
    symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    symbols = [s for s in symbols if s not in EXCLUDED]
    if not symbols:
        raise ValueError("No valid symbols supplied.")
    if len(symbols) > 30:
        raise ValueError("Maximum 30 symbols per backtest.")
    if days < 7 or days > 365:
        raise ValueError("days must be between 7 and 365.")
    data, errors = {}, []
    for sym in symbols:
        try:
            candles = fetch_history_candles(sym, "15m", days)
            data[sym] = _prepare(candles, sym)
        except Exception as exc:
            errors.append(f"{sym}: {exc}")
    if not data:
        raise RuntimeError("No market data could be loaded. " + "; ".join(errors))
    baseline = run_backtest(data, initial_capital, False, fee_pct, slippage_pct)
    be = run_backtest(data, initial_capital, True, fee_pct, slippage_pct)
    return {
        "timeframe": "15m",
        "days_requested": days,
        "symbols_requested": symbols,
        "symbols_loaded": list(data),
        "symbol_errors": errors,
        "data_start": min(_fmt_ts(d["rows"][0]["ts"]) for d in data.values()),
        "data_end": max(_fmt_ts(d["rows"][-1]["ts"]) for d in data.values()),
        "assumptions": {
            "RSI": "Wilder RSI(14), BUY cross 30/40/50, SELL cross down 60",
            "HMA": "HMA(65), rising and close >= HMA; same confirmed candle",
            "entry": "next 15m candle open after BUY confirmation",
            "SL": "1.20%",
            "TTP": "activate +1.00%, trail 0.35%",
            "fees_pct_each_side": fee_pct,
            "slippage_pct_each_side": slippage_pct,
            "max_parallel": 4,
            "position_sizing": "98% of free cash / 4, max 1,000 USDC",
            "BE_variant": "trigger +0.60%, gross stop +0.45%, fees deducted separately",
            "universe_warning": "Fixed current/default symbols; historical Top-20 universe is not reconstructed.",
            "ohlc_warning": "Ambiguous intrabar stop ordering is handled conservatively and counted.",
        },
        "baseline": baseline,
        "break_even": be,
    }
