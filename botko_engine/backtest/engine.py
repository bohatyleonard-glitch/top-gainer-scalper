"""Replay the bot's own strategies on past OKX candles (read-only, never orders).

Every strategy is a fresh instance with the owner's current settings and reads the
candles through the same ``candle_reader`` interface as the live bot, so BUY/SELL
rules are exactly the live ones. Approximations (stated in the result):

* a BUY fills at the open of the candle after the signal candle (the bot buys
  within seconds of the close); a SELL signal on a closed candle likewise;
* stops between candles (live stop / ATR / take-profit) fill at the stop price,
  or at the open when the candle opened through it; a stop is assumed to hit
  before a take-profit inside the same candle (conservative);
* one position per pair (entry mode B add-ons are not simulated);
* a taker fee is charged on both sides; no slippage beyond that.
"""
from __future__ import annotations

import bisect
import copy
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Iterable

from botko_engine.positions.exit_manager import ExitManager
from botko_engine.positions.manager import Position

TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "45m": 2_700_000,
         "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "1d": 86_400_000}
DEFAULT_FEE_PCT = 0.1      # OKX SPOT taker fee, regular tier
WINDOW = 300               # candles a strategy reads per evaluation (as live)


class JobCancelled(Exception):
    """The owner cancelled a running backtest / optimizer job."""


class _MemoryStore:
    """Strategy state store for ExitManager, kept in memory for one replay."""

    def __init__(self):
        self.states: dict[str, dict[str, dict]] = {}

    def load_strategy_states(self, namespace):
        return {k: dict(v) for k, v in self.states.get(namespace, {}).items()}

    def save_strategy_state(self, namespace, key, state, updated_at_ms=None):
        self.states.setdefault(namespace, {})[key] = dict(state)


@dataclass
class _Open:
    entry: float          # fill price
    cost_price: float     # entry incl. buy fee (bot's cost basis)
    opened_ms: int
    signal_ts: str
    reason: str


def _row(c: list) -> dict:
    return {"ts": int(c[0]), "open": float(c[1]), "high": float(c[2]), "low": float(c[3]), "close": float(c[4])}


def replay(instrument: str, candles: list[list], strategy, timeframe: str, *,
           exits: ExitManager | None = None, fee_pct: float = DEFAULT_FEE_PCT,
           warmup: int = WINDOW - 1, yield_every: int = 0,
           feeds: dict[tuple[str, str], list[list]] | None = None, keep_trades: bool = False,
           market_filter=None, tick: Callable[[], None] | None = None,
           chop_filter=None) -> dict[str, Any]:
    """Replay one strategy on one pair. ``candles``: OKX rows, oldest first, closed only.

    ``feeds`` holds other candle series a strategy reads, keyed (instrument, bar);
    only candles that had CLOSED by the current candle's close are returned.
    """
    tf = str(timeframe).lower()
    tf_ms = TF_MS.get(tf, 900_000)
    fee = fee_pct / 100
    state = {"cur": 0}
    feed_index = {(str(i).upper(), str(b).lower()): (rows, [int(r[0]) for r in rows])
                  for (i, b), rows in (feeds or {}).items()}

    def reader(inst, bar, limit):
        key = (str(inst).upper(), str(bar).lower())
        if key != (instrument.upper(), tf) and (key in feed_index or key[0] != instrument.upper()):
            if key not in feed_index:
                return {"code": "0", "data": []}
            rows, stamps = feed_index[key]
            closed_by = int(candles[state["cur"]][0]) + tf_ms - TF_MS.get(key[1], tf_ms)
            end = bisect.bisect_right(stamps, closed_by)
            part = rows[max(0, end - min(int(limit), WINDOW)):end]
            return {"code": "0", "data": [list(r[:8]) + ["1"] for r in reversed(part)]}
        end = state["cur"] + 1
        rows = candles[max(0, end - min(int(limit), WINDOW)):end]
        return {"code": "0", "data": [list(r[:8]) + ["1"] for r in reversed(rows)]}

    strategy.candle_reader = reader
    if hasattr(strategy, "clock"):
        strategy.clock = lambda: (int(candles[state["cur"]][0]) + tf_ms) / 1000
    has_own_exits = callable(getattr(strategy, "exit_decision", None))
    trades: list[dict] = []
    pos: _Open | None = None
    filtered = 0

    def close(exit_price: float, reason: str, at_ms: int):
        nonlocal pos
        net = exit_price * (1 - fee)
        pct = (net / pos.cost_price - 1) * 100
        trades.append({"entry": pos.entry, "exit": exit_price, "pct": round(pct, 3), "reason": reason,
                       "buy_reason": pos.reason, "opened_ms": pos.opened_ms, "closed_ms": at_ms,
                       "minutes": round((at_ms - pos.opened_ms) / 60_000)})
        strategy.mark_sell(instrument, str(candles[state["cur"]][0]))
        pos = None

    for cur in range(max(warmup, 1), len(candles) - 1):
        state["cur"] = cur
        if yield_every and cur % yield_every == 0:
            if tick is not None:
                tick()      # pause / cancel of the job
            time.sleep(0)   # let the live bot's thread run
        nxt = _row(candles[cur + 1])
        if pos is not None:
            position = Position(instrument=instrument, base_currency=instrument.split("-")[0],
                                quote_currency="USDC", quantity=Decimal("1"),
                                average_entry_price=Decimal(str(pos.cost_price)),
                                remaining_cost_usdc=Decimal(str(pos.cost_price)), opened_at_ms=pos.opened_ms,
                                last_fill_at_ms=pos.opened_ms, buy_fills=1, sell_fills=0)
            if has_own_exits:
                d = strategy.exit_decision(position, tf)
                if d.get("reason"):
                    close(nxt["open"], str(d["reason"]), nxt["ts"])
                    continue
                stop, tp = d.get("live_stop"), d.get("live_take_profit")
                # Levels hit while the next candle trades: the highest one is reached first on the way down.
                levels = [(float(v), r) for v, r in ((stop, d.get("live_stop_reason") or "LIVE_STOP"),
                                                     (d.get("live_exit_below"), d.get("live_exit_reason") or "LIVE_EXIT"))
                          if v is not None and nxt["low"] <= float(v)]
                if levels:
                    level, why = max(levels)
                    close(min(level, nxt["open"]), str(why), nxt["ts"])
                elif tp is not None and nxt["high"] >= float(tp):
                    close(max(float(tp), nxt["open"]), "TAKE_PROFIT", nxt["ts"])
                continue
            # APEX: protective exits of the ExitManager + RSI sell, as in the live bot.
            c = candles[cur]
            stop = pos.cost_price * (1 - float(exits.settings.stop_loss_pct) / 100)
            if int(c[0]) >= pos.opened_ms:
                try:
                    decision = exits.evaluate(position, {"timestamp_ms": int(c[0]), "high": c[2], "low": c[3],
                                                         "close": c[4], "confirm": "1"})
                except ValueError:
                    decision = None
                if decision is not None and decision.action == "EXIT_SIGNAL":
                    close(nxt["open"], decision.reason, nxt["ts"])
                    continue
                if decision is not None and decision.stop_price is not None:
                    stop = float(decision.stop_price)
            ev = strategy.evaluate(instrument, tf)
            if ev.get("sell"):
                close(nxt["open"], "RSI_SELL", nxt["ts"])
            elif nxt["low"] <= stop:
                close(min(stop, nxt["open"]), "LIVE_STOP", nxt["ts"])
            continue
        ev = strategy.evaluate(instrument, tf)
        if ev.get("buy") and market_filter is not None and market_filter.settings.enabled \
                and not market_filter.check(reader)["ok"]:
            filtered += 1
            continue
        if ev.get("buy") and chop_filter is not None and chop_filter.enabled:
            from botko_engine.strategy import chop_filter as chop
            if not chop.check(chop_filter, reader, instrument, tf)["ok"]:
                filtered += 1
                continue
        limit = ev.get("limit_price")
        if not ev.get("buy") and limit is not None and nxt["low"] <= float(limit):
            # A strategy buy limit (Swing Fib) fills while the next candle trades.
            if market_filter is not None and market_filter.settings.enabled \
                    and not market_filter.check(reader)["ok"]:
                filtered += 1
                continue
            if chop_filter is not None and chop_filter.enabled:
                from botko_engine.strategy import chop_filter as chop
                if not chop.check(chop_filter, reader, instrument, tf)["ok"]:
                    filtered += 1
                    continue
            entry = min(nxt["open"], float(limit))
            pos = _Open(entry=entry, cost_price=entry * (1 + fee), opened_ms=nxt["ts"],
                        signal_ts=str(ev.get("signal_candle_ts") or candles[cur][0]),
                        reason=str(ev.get("buy_zone") or "Limit na dne"))
            strategy.mark_buy(instrument, pos.signal_ts)
            stop = ev.get("limit_stop")
            if stop is not None and nxt["low"] <= float(stop):
                close(float(stop), "STOP_LOSS", nxt["ts"])   # the same candle fell through the stop
            continue
        if ev.get("buy"):
            entry = nxt["open"]
            pos = _Open(entry=entry, cost_price=entry * (1 + fee), opened_ms=nxt["ts"],
                        signal_ts=str(ev.get("signal_candle_ts") or candles[cur][0]),
                        reason=str(ev.get("buy_zone") or "BUY"))
            strategy.mark_buy(instrument, pos.signal_ts)
    open_trade = None
    if pos is not None:
        last = float(candles[-1][4])
        open_trade = {"entry": pos.entry, "last": last,
                      "pct": round((last * (1 - fee) / pos.cost_price - 1) * 100, 3)}
    result = summarize(trades, open_trade)
    result["filtered_buys"] = filtered
    if keep_trades:
        result["all_trades"] = trades
        if pos is not None and open_trade is not None:
            # Still open at the end: valued at the last close (for the account simulation).
            result["open_position"] = {"opened_ms": pos.opened_ms, "closed_ms": int(candles[-1][0]),
                                       "pct": open_trade["pct"], "open": True}
    return result


def summarize(trades: list[dict], open_trade: dict | None = None) -> dict[str, Any]:
    pcts = [t["pct"] for t in trades]
    wins = [p for p in pcts if p > 0]
    losses = [p for p in pcts if p <= 0]
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for p in pcts:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": len(pcts), "wins": len(wins),
        "win_rate_pct": round(len(wins) / len(pcts) * 100, 1) if pcts else None,
        "total_pct": round(sum(pcts), 2), "avg_pct": round(sum(pcts) / len(pcts), 3) if pcts else None,
        "best_pct": round(max(pcts), 2) if pcts else None, "worst_pct": round(min(pcts), 2) if pcts else None,
        "profit_factor": (round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None),
        "max_drawdown_pct": round(max_dd, 2),
        "avg_minutes": round(sum(t["minutes"] for t in trades) / len(trades)) if trades else None,
        "open_trade": open_trade, "last_trades": trades[-5:],
    }


def run(pairs: dict[str, list[list]], factories: dict[str, Callable[[], Any]], timeframe: str, *,
        exit_settings=None, fee_pct: float = DEFAULT_FEE_PCT, progress: Callable[[int, int], None] | None = None,
        yield_every: int = 25, feeds: dict[tuple[str, str], list[list]] | None = None,
        market_filter_settings=None, tick: Callable[[], None] | None = None,
        chop_filter_settings=None) -> dict[str, Any]:
    """Replay every strategy on every pair and rank them (the advisor)."""
    results: dict[str, dict[str, dict]] = {}
    sim_trades: dict[str, list[dict]] = {}
    total = len(pairs) * len(factories)
    done = 0
    for instrument, candles in pairs.items():
        results[instrument] = {}
        for key, factory in factories.items():
            exits = ExitManager(_MemoryStore(), copy.deepcopy(exit_settings), namespace="BACKTEST") \
                if exit_settings is not None else None
            try:
                mf = None
                if market_filter_settings is not None and market_filter_settings.enabled:
                    from botko_engine.strategy.market_filter import MarketFilter
                    mf = MarketFilter(copy.deepcopy(market_filter_settings), cache_sec=0)
                r = replay(instrument, candles, factory(), timeframe, exits=exits,
                           fee_pct=fee_pct, yield_every=yield_every, feeds=feeds,
                           market_filter=mf, tick=tick, keep_trades=True,
                           chop_filter=chop_filter_settings if chop_filter_settings is not None
                           and chop_filter_settings.enabled else None)
                sim_trades.setdefault(key, []).extend(sim_rows(instrument, r))
                r.pop("all_trades", None)
                r.pop("open_position", None)
                results[instrument][key] = r
            except JobCancelled:
                raise
            except Exception as exc:     # one broken pair/strategy must not stop the report
                results[instrument][key] = {"error": f"{type(exc).__name__}: {exc}"[:200], "trades": 0}
            done += 1
            if progress:
                progress(done, total)
    return {"pairs": results, "strategies": rank_strategies(results), "advice": advise(results),
            "_trades": sim_trades}


def sim_rows(instrument: str, replay_result: dict) -> list[dict]:
    """Minimal trade rows for the account simulation (closed trades + one still open)."""
    rows = [{"instrument": instrument, "opened_ms": t["opened_ms"], "closed_ms": t["closed_ms"], "pct": t["pct"]}
            for t in replay_result.get("all_trades") or []]
    if replay_result.get("open_position"):
        rows.append({"instrument": instrument, **replay_result["open_position"]})
    return rows


def rank_strategies(results: dict[str, dict[str, dict]]) -> list[dict]:
    keys = sorted({k for per in results.values() for k in per})
    out = []
    for key in keys:
        rows = [per[key] for per in results.values() if key in per and "error" not in per[key]]
        trades = sum(r["trades"] for r in rows)
        wins = sum(r["wins"] for r in rows)
        total = sum(r["total_pct"] for r in rows)
        out.append({"strategy": key, "trades": trades, "wins": wins,
                    "win_rate_pct": round(wins / trades * 100, 1) if trades else None,
                    "total_pct": round(total, 2), "avg_pct": round(total / trades, 3) if trades else None,
                    "pairs_positive": sum(1 for r in rows if r["total_pct"] > 0),
                    "pairs": len(rows)})
    return sorted(out, key=lambda r: r["total_pct"], reverse=True)


def advise(results: dict[str, dict[str, dict]], min_trades: int = 2) -> list[dict]:
    """Best strategy per pair: highest total % with at least ``min_trades`` trades."""
    advice = []
    for instrument, per in results.items():
        ok = [(k, r) for k, r in per.items() if "error" not in r and r["trades"] >= min_trades]
        if not ok:
            advice.append({"instrument": instrument, "strategy": None, "note": "málo obchodov na vyhodnotenie"})
            continue
        key, best = max(ok, key=lambda kr: (kr[1]["total_pct"], kr[1]["win_rate_pct"] or 0))
        advice.append({"instrument": instrument, "strategy": key, "total_pct": best["total_pct"],
                       "trades": best["trades"], "win_rate_pct": best["win_rate_pct"],
                       "note": "zisková" if best["total_pct"] > 0 else "žiadna stratégia tu nebola zisková"})
    return sorted(advice, key=lambda a: a.get("total_pct") or -1e9, reverse=True)
