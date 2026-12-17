"""APEX 6.12 RSI 3-zone strategy port for Botko.

Signal generation only: this module never places, cancels, or amends orders.
The RSI/candle/crossover rules below are ported from the supplied APEX 6.12
source. Execution and accounting remain in Botko's independent modules.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Callable, Any
import time

from .filters.fibonacci import FibonacciBuyFilter, compute_heikin_ashi_ohlc


@dataclass
class Apex612Settings:
    rsi_enabled: bool = True
    rsi_len: int = 14
    rsi_buy1_enabled: bool = True
    rsi_buy1_level: float = 35.0
    rsi_buy2_enabled: bool = True
    rsi_buy2_level: float = 40.0
    rsi_buy3_enabled: bool = True
    rsi_buy3_level: float = 52.0
    rsi_sell_level: float = 70.0
    rsi_only_confirmed: bool = True
    rsi_sell_exit_enabled: bool = True
    candle_type: str = "normal"
    rsi_smooth_enabled: bool = True
    rsi_smooth_type: str = "SMA"
    rsi_smooth_len: int = 3
    require_fresh_buy_after_exit: bool = True
    reentry_cooldown_sec: float = 120.0
    rsi_15m_filter_enabled: bool = True
    fib_filter_enabled: bool = False
    fib_pivot_len: int = 2
    hma_enabled: bool = False
    hma_period: int = 65
    fib_selected_level: str = "0.786"

    def validate(self) -> None:
        if not 2 <= int(self.rsi_len) <= 100:
            raise ValueError("RSI length musí byť v rozsahu 2 až 100.")
        if not 1 <= int(self.rsi_smooth_len) <= 30:
            raise ValueError("RSI smoothing length musí byť v rozsahu 1 až 30.")
        if str(self.candle_type).lower() not in {"normal", "heikin_ashi"}:
            raise ValueError("Nepodporovaný typ sviečok.")
        if str(self.rsi_smooth_type).upper() not in {"SMA", "EMA", "RMA"}:
            raise ValueError("Nepodporovaný RSI smoothing.")
        if not 1 <= int(self.fib_pivot_len) <= 10:
            raise ValueError("Fibonacci pivot length musí byť v rozsahu 1 až 10.")
        if not 2 <= int(self.hma_period) <= 200:
            raise ValueError("HMA period musí byť v rozsahu 2 až 200.")
        if str(self.fib_selected_level) not in {"0.50", "0.618", "0.786", "1.272"}:
            raise ValueError("Nepodporovaná Fibonacci nákupná hladina.")

        # Persisted settings and direct Python callers must receive the same
        # finite-number protection as the dashboard API's constrained fields.
        numeric_levels = (
            self.rsi_buy1_level,
            self.rsi_buy2_level,
            self.rsi_buy3_level,
            self.rsi_sell_level,
        )
        if any(not math.isfinite(float(level)) or not 0.0 <= float(level) <= 100.0
               for level in numeric_levels):
            raise ValueError("RSI hladiny musia byť konečné čísla v rozsahu 0 až 100.")
        cooldown = float(self.reentry_cooldown_sec)
        if not math.isfinite(cooldown) or not 0.0 <= cooldown <= 86400.0:
            raise ValueError("Cooldown musí byť konečné číslo v rozsahu 0 až 86400 sekúnd.")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def compute_heikin_ashi_closes(candles: list) -> list[float]:
    out: list[float] = []
    prev_open = prev_close = None
    for candle in candles:
        o, h, low, close = (_f(candle[i]) for i in (1, 2, 3, 4))
        ha_close = (o + h + low + close) / 4.0
        ha_open = (o + close) / 2.0 if prev_open is None else (prev_open + prev_close) / 2.0
        out.append(ha_close)
        prev_open, prev_close = ha_open, ha_close
    return out


def compute_tradingview_rsi_series(closes: list[float], length: int) -> list[float | None]:
    n = len(closes)
    values: list[float | None] = [None] * n
    if n <= length or length < 2:
        return values
    gains, losses = [0.0] * n, [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        elif diff < 0:
            losses[i] = -diff
    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    values[length] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    alpha = 1.0 / length
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) * alpha
        avg_loss = (avg_loss * (length - 1) + losses[i]) * alpha
        values[i] = 100.0 if avg_loss == 0 and avg_gain > 0 else (50.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    return values


def smooth_rsi_series(values: list[float | None], smooth_type: str = "EMA", smooth_len: int = 3) -> list[float | None]:
    n = len(values)
    length = max(1, min(30, int(smooth_len)))
    if length <= 1 or n == 0:
        return list(values)
    mode = str(smooth_type or "EMA").upper().strip()
    out: list[float | None] = [None] * n
    first = next((i for i, v in enumerate(values) if v is not None), None)
    if first is None:
        return out
    if mode == "SMA":
        for i in range(first + length - 1, n):
            window = [values[j] for j in range(i - length + 1, i + 1) if values[j] is not None]
            if len(window) == length:
                out[i] = sum(window) / length
        return out
    alpha = (1.0 / length) if mode == "RMA" else (2.0 / (length + 1.0))
    valid = [(i, float(values[i])) for i in range(first, n) if values[i] is not None]
    if len(valid) < length:
        return out
    init_idx, _ = valid[length - 1]
    acc = sum(v for _, v in valid[:length]) / length
    out[init_idx] = acc
    for idx, value in valid[length:]:
        acc = alpha * value + (1.0 - alpha) * acc
        out[idx] = acc
    return out


def _wma_series(values: list[float], period: int) -> list[float | None]:
    period = max(1, int(period))
    out: list[float | None] = [None] * len(values)
    denominator = period * (period + 1) / 2.0
    for i in range(period - 1, len(values)):
        window = values[i - period + 1:i + 1]
        out[i] = sum((j + 1) * value for j, value in enumerate(window)) / denominator
    return out


def compute_hma_series(closes: list[float], period: int = 65) -> list[float | None]:
    """Compute TradingView-style Hull MA using WMA(2*WMA(n/2)-WMA(n), sqrt(n))."""
    period = max(2, int(period))
    half = max(1, period // 2)
    root = max(1, int(math.sqrt(period)))
    wma_half = _wma_series(closes, half)
    wma_full = _wma_series(closes, period)
    diff = [
        (2.0 * wma_half[i] - wma_full[i])
        if wma_half[i] is not None and wma_full[i] is not None else 0.0
        for i in range(len(closes))
    ]
    raw = _wma_series(diff, root)
    first_valid = period + root - 2
    return [value if i >= first_valid else None for i, value in enumerate(raw)]


class Apex612Strategy:
    """Stateful APEX RSI signal evaluator with an injected public candle reader."""

    def __init__(
        self,
        candle_reader: Callable[[str, str, int], dict],
        settings: Apex612Settings | None = None,
        runtime_store=None,
        clock: Callable[[], float] | None = None,
    ):
        self.candle_reader = candle_reader
        self.settings = settings or Apex612Settings()
        self.runtime_store = runtime_store
        self.clock = clock or time.time
        self.last_trade_time: dict[str, float] = {}
        self.last_buy_candle: dict[str, str] = {}
        self.last_sell_candle: dict[str, str] = {}
        self.awaiting_fresh_buy: dict[str, bool] = {}
        self.rsi_was_below_buy: dict[str, bool] = {}
        # Open inventory is deliberately not restored from this state. It is
        # rebuilt from confirmed fills by PositionManager.
        self.active_positions: set[str] = set()
        self.last_signal: dict[str, dict] = {}
        self.fibonacci_filter = FibonacciBuyFilter()
        self._restore_runtime_state()

    def _restore_runtime_state(self) -> None:
        if self.runtime_store is None:
            return
        saved = self.runtime_store.load_strategy_runtime_state("apex_612_rsi")
        for instrument, state in saved.items():
            pair = str(instrument or "").strip().upper()
            if not pair.endswith("-USDC") or pair.count("-") != 1:
                continue
            coin = pair.split("-", 1)[0]
            last_trade_time = float(state.get("last_trade_time", 0.0))
            if not math.isfinite(last_trade_time) or last_trade_time < 0:
                raise ValueError(f"Invalid persisted runtime state for {pair}")
            self.last_trade_time[coin] = last_trade_time
            self.last_buy_candle[coin] = str(state.get("last_buy_candle") or "")
            self.last_sell_candle[coin] = str(state.get("last_sell_candle") or "")
            self.awaiting_fresh_buy[coin] = bool(state.get("awaiting_fresh_buy", 0))
            self.rsi_was_below_buy[coin] = bool(state.get("rsi_was_below_buy", 0))

    def refresh_runtime_state(self, instrument: str) -> None:
        """Refresh one instrument's persisted runtime after accounting reconciliation."""
        pair = str(instrument or "").strip().upper()
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT strategy state can be refreshed")
        if self.runtime_store is None:
            return
        saved = self.runtime_store.load_strategy_runtime_state("apex_612_rsi").get(pair)
        if saved is None:
            return
        coin = pair.split("-", 1)[0]
        self.last_trade_time[coin] = float(saved.get("last_trade_time", 0.0))
        self.last_buy_candle[coin] = str(saved.get("last_buy_candle") or "")
        self.last_sell_candle[coin] = str(saved.get("last_sell_candle") or "")
        self.awaiting_fresh_buy[coin] = bool(saved.get("awaiting_fresh_buy", 0))
        self.rsi_was_below_buy[coin] = bool(saved.get("rsi_was_below_buy", 0))

    def _persist_runtime_state(self, coin: str) -> None:
        if self.runtime_store is None:
            return
        self.runtime_store.save_strategy_runtime_state(
            "apex_612_rsi",
            f"{coin}-USDC",
            {
                "last_trade_time": self.last_trade_time.get(coin, 0.0),
                "last_buy_candle": self.last_buy_candle.get(coin, ""),
                "last_sell_candle": self.last_sell_candle.get(coin, ""),
                "awaiting_fresh_buy": self.awaiting_fresh_buy.get(coin, False),
                "rsi_was_below_buy": self.rsi_was_below_buy.get(coin, False),
            },
            int(self.clock() * 1000),
        )

    def _rsi(self, closes: list[float]) -> list[float | None]:
        raw = compute_tradingview_rsi_series(closes, int(self.settings.rsi_len))
        if self.settings.rsi_smooth_enabled:
            return smooth_rsi_series(raw, self.settings.rsi_smooth_type, self.settings.rsi_smooth_len)
        return raw

    def _candles(self, symbol: str, tf: str) -> list:
        response = self.candle_reader(symbol, tf, 300)
        if not isinstance(response, dict) or response.get("code") != "0":
            return []
        rows = response.get("data")
        if not isinstance(rows, list) or not rows:
            return []

        # OKX returns newest-first candles. Validate the complete OHLC series
        # before reversing it: silently coercing malformed prices to 0.0 can
        # manufacture RSI crosses from corrupt market data.
        chronological = list(reversed(rows))
        previous_ts = None
        for row in chronological:
            if not isinstance(row, (list, tuple)) or len(row) <= 8:
                return []
            try:
                timestamp = int(row[0])
                open_price, high, low, close = (float(row[i]) for i in (1, 2, 3, 4))
            except (TypeError, ValueError, OverflowError):
                return []
            prices = (open_price, high, low, close)
            if (timestamp <= 0 or any(not math.isfinite(value) or value <= 0 for value in prices)
                    or high < max(open_price, close, low)
                    or low > min(open_price, close, high)
                    or str(row[8]) not in {"0", "1"}):
                return []
            if previous_ts is not None and timestamp <= previous_ts:
                return []
            previous_ts = timestamp
        return chronological

    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        self.settings.validate()
        coin = symbol.split("-")[0]
        tf = str(bar_tf or "15m").lower().strip()
        s = self.settings
        min_needed = max(35, int(s.rsi_len) + 20)
        candles = self._candles(symbol, tf)
        if len(candles) < min_needed:
            return self._result(symbol, "NO_DATA", "CHYBA DAT", reason="Nedostatok sviečok pre RSI")
        current_price = _f(candles[-1][4])
        # The Fibonacci condition is explicitly evaluated only after candle close.
        # Therefore enabling it also forces the signal candle to be confirmed,
        # even if the separate RSI-only-confirmed option is switched off.
        confirmed_required = bool(s.rsi_only_confirmed or s.fib_filter_enabled)
        if confirmed_required:
            # OKX confirm="1" is authoritative: include every closed candle,
            # even when the newest returned row is already marked confirmed.
            # An open candle (confirm="0") is excluded without positional slicing.
            eval_candles = [
                c for c in candles
                if len(c) > 8 and str(c[8]) == "1"
            ]
            if len(eval_candles) < min_needed:
                return self._result(
                    symbol,
                    "NO_DATA",
                    "Nedostatok potvrdených sviečok pre RSI",
                    reason="Nedostatok potvrdených sviečok",
                    price=current_price,
                )
        else:
            eval_candles = candles

        # The reported strategy price must belong to the same candle as the
        # RSI signal. With confirmed-only mode, candles[-1] may be an open bar.
        signal_price = _f(eval_candles[-1][4])
        closes = compute_heikin_ashi_closes(eval_candles) if s.candle_type == "heikin_ashi" else [_f(c[4]) for c in eval_candles]
        rsi = self._rsi(closes)
        curr = rsi[-1] if rsi else None
        prev = rsi[-2] if len(rsi) > 1 else None
        candle_ts = str(eval_candles[-1][0]) if eval_candles else ""
        if curr is None or prev is None:
            return self._result(symbol, "WAIT", "Nedostatok dát pre RSI", price=signal_price, rsi=curr, candle_ts=candle_ts)
        zones = []
        if s.rsi_buy1_enabled:
            zones.append(("BUY1", float(s.rsi_buy1_level)))
        if s.rsi_buy2_enabled:
            zones.append(("BUY2", float(s.rsi_buy2_level)))
        if s.rsi_buy3_enabled:
            zones.append(("BUY3", float(s.rsi_buy3_level)))
        zones.sort(key=lambda x: x[1])
        crossed = [(name, level) for name, level in zones if prev <= level and curr > level]
        matched = crossed[0] if crossed else ("", 0.0)
        sell_cross = prev >= float(s.rsi_sell_level) and curr < float(s.rsi_sell_level)
        if zones and (curr <= max(x[1] for x in zones) or prev <= max(x[1] for x in zones)):
            self.rsi_was_below_buy[coin] = True
        cooldown = max(0.0, float(s.reentry_cooldown_sec))
        since = self.clock() - self.last_trade_time.get(coin, 0.0)
        buy = False
        block = ""
        if not s.rsi_enabled:
            block = "RSI indikátor vypnutý"
        elif not zones:
            block = "Všetky 3 BUY hladiny sú vypnuté"
        elif crossed:
            if coin in self.active_positions:
                block = "Token už je nakúpený"
            elif self.last_sell_candle.get(coin) == candle_ts:
                # A confirmed candle that caused a SELL cannot also authorize
                # a fresh BUY later when the wall-clock cooldown expires.
                block = "Čakám na novú potvrdenú sviečku po predaji"
            elif self.last_buy_candle.get(coin) == candle_ts:
                block = "Čakám na nový RSI BUY signál po predaji"
            elif s.require_fresh_buy_after_exit and self.awaiting_fresh_buy.get(coin, False):
                # We are already inside the "crossed" branch: at least one
                # enabled BUY level has just been crossed from below to above.
                # That crossing itself is the required fresh post-SELL signal;
                # do not require a separate drop below the highest BUY level.
                if since >= cooldown:
                    self.awaiting_fresh_buy[coin] = False
                    self.rsi_was_below_buy[coin] = False
                    buy = True
                else:
                    block = f"Pauza po predaji ({int(cooldown - since)}s)"
            elif since < cooldown:
                block = f"Pauza po obchode ({int(cooldown - since)}s)"
            else:
                self.rsi_was_below_buy[coin] = False
                buy = True
        if buy and s.rsi_15m_filter_enabled and tf in {"3m", "5m", "8m", "10m"}:
            c15 = self._candles(symbol, "15m")
            if confirmed_required:
                c15_eval = [
                    c for c in c15
                    if len(c) > 8 and str(c[8]) == "1"
                ]
            else:
                c15_eval = c15

            if len(c15_eval) < min_needed:
                buy, block = False, "Chýbajú potvrdené 15M dáta pre filter"
            else:
                closes15 = (
                    compute_heikin_ashi_closes(c15_eval)
                    if s.candle_type == "heikin_ashi"
                    else [_f(c[4]) for c in c15_eval]
                )
                r15 = self._rsi(closes15)
                live15 = r15[-1] if r15 else None
                if live15 is None or live15 < matched[1]:
                    buy, block = False, f"15M RSI {live15 if live15 is not None else 'N/A'} < {matched[1]:.0f}"

        hma_values = compute_hma_series(closes, s.hma_period) if s.hma_enabled else []
        valid_hma = [value for value in hma_values if value is not None]
        hma_current = valid_hma[-1] if valid_hma else None
        hma_previous = valid_hma[-2] if len(valid_hma) >= 2 else None
        if buy and s.hma_enabled:
            if hma_previous is None or hma_current is None:
                buy = False
                block = f"HMA {s.hma_period}: nedostatok dát"
            elif hma_current <= hma_previous:
                buy = False
                block = f"HMA {s.hma_period} klesá alebo je rovná – BUY zablokovaný"

        fib_result = None
        if buy and s.fib_filter_enabled:
            fib_candles = (
                compute_heikin_ashi_ohlc(eval_candles)
                if str(s.candle_type).lower() == "heikin_ashi"
                else eval_candles
            )
            fib_signal_price = closes[-1] if str(s.candle_type).lower() == "heikin_ashi" else signal_price
            fib_result = self.fibonacci_filter.evaluate(
                fib_candles,
                fib_signal_price,
                pivot_len=s.fib_pivot_len,
                selected_level=s.fib_selected_level,
            )
            if not fib_result.allowed:
                buy = False
                block = (
                    f"Fibonacci filter: {fib_result.reason} "
                    + (f"(Fib {fib_result.selected_level} = {fib_result.level_price:.8g}, "
                       f"close = {fib_result.signal_price:.8g})"
                       if fib_result.level_price is not None
                       else "(zvolená Fib hladina zatiaľ nie je vypočítateľná)")
                )

        sell = bool(
            s.rsi_enabled
            and s.rsi_sell_exit_enabled
            and coin in self.active_positions
            and sell_cross
            and self.last_sell_candle.get(coin) != candle_ts
        )
        if coin in self.active_positions:
            signal = "SELL" if sell else "HOLD"
        elif buy and not exit_only_for_active:
            signal = "BUY"
        elif block:
            signal = "BLOCKED"
        else:
            signal = "WAIT"
        note = f"[{'HA' if s.candle_type == 'heikin_ashi' else 'NORM'}] RSI({s.rsi_len}) {curr:.2f} (pred {prev:.2f}) | BUY>{'/'.join(f'{v:.0f}' for _, v in zones) or 'OFF'} / SELL<{s.rsi_sell_level:.0f}"
        result = {
            "symbol": symbol,
            "signal": signal,
            "buy": bool(buy and not exit_only_for_active),
            "buy_zone": f"{matched[0]} ({matched[1]:.0f})" if matched[0] else "",
            "sell": sell,
            "sell_reason": f"RSI SELL (pretnutie {s.rsi_sell_level:.1f} zhora nadol)" if sell else "",
            "block_reason": block,
            "signal_note": note,
            "signal_candle_ts": candle_ts,
            "signal_candle_confirmed": bool(eval_candles and len(eval_candles[-1]) > 8 and str(eval_candles[-1][8]) == "1"),
            "price": signal_price,
            "rsi": curr,
            "rsi_previous": prev,
            "fib_filter_enabled": bool(s.fib_filter_enabled),
            "fib_selected_level": s.fib_selected_level if s.fib_filter_enabled else None,
            "hma_filter_enabled": bool(s.hma_enabled),
            "hma_period": int(s.hma_period),
            "hma_value": hma_current,
            "hma_previous": hma_previous,
            "hma_rising": (hma_current > hma_previous) if hma_current is not None and hma_previous is not None else None,
            "fib_level_price": fib_result.level_price if fib_result else None,
            "fib_filter_allowed": fib_result.allowed if fib_result else None,
            "timeframe": tf,
            "strategy": "APEX 6.12 RSI 3 ZONES",
        }
        self.last_signal[coin] = result
        self._persist_runtime_state(coin)
        return result

    def mark_buy(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0]
        self.active_positions.add(coin)
        self.last_trade_time[coin] = self.clock()
        if candle_ts:
            self.last_buy_candle[coin] = candle_ts
        self._persist_runtime_state(coin)

    def mark_sell(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0]
        self.active_positions.discard(coin)
        self.last_trade_time[coin] = self.clock()
        if candle_ts:
            self.last_sell_candle[coin] = candle_ts
        self.awaiting_fresh_buy[coin] = bool(self.settings.require_fresh_buy_after_exit)
        self.rsi_was_below_buy[coin] = False
        self._persist_runtime_state(coin)

    def _result(self, symbol: str, signal: str, note: str, **extra) -> dict:
        result = {
            "symbol": symbol,
            "signal": signal,
            "buy": False,
            "buy_zone": "",
            "sell": False,
            "sell_reason": "",
            "block_reason": extra.pop("reason", ""),
            "signal_note": note,
            "signal_candle_ts": extra.pop("candle_ts", ""),
            "strategy": "APEX 6.12 RSI 3 ZONES",
            **extra,
        }
        self.last_signal[symbol.split("-")[0]] = result
        return result
