"""Volume oscillator + Fibonacci strategy (port of the owner's TradingView script
"AI DOKAZAL SOM TO (Debug & Visual Sync)", with the options of the
"AI MOZOG + FIB 0.618" variant).

Indicator side (computed on Heikin-Ashi candles, like ``ticker.heikinashi``):
  volume_direction = +volume on a green HA candle, -volume on a red one
  oscillator       = EMA(fast) - EMA(slow) of volume_direction
  signal_line      = EMA(oscillator, signal_len)
  predicted        = oscillator + WMA3(linreg slope over pred_look bars)
  fib levels       = last confirmed pivot high / low (pivot_len bars each side)

Differences from TradingView that are deliberate (safer for real orders):
  * only CONFIRMED candles are used, so a signal never appears and vanishes;
  * stops / break-even / trailing TP use the REAL entry price of the OKX fill
    and REAL candle closes, not Heikin-Ashi prices;
  * an optional fixed stop-loss is added (the script has only a trailing stop).

The strategy is stateless for exits: every evaluation recomputes the trade
path from the position's entry price and the candles that closed after the
fill, so a restart never loses the trailing / break-even state.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

MODES = ("ALL_GREEN", "BREAKOUT", "FIB_TOUCH", "FIB_0618")
MODE_LABELS = {"ALL_GREEN": "All Green", "BREAKOUT": "Breakout", "FIB_TOUCH": "Fibonacci Touch",
               "FIB_0618": "Nákup na 0.618 (stop 0.786)"}
FIB_LEVELS = ("0.5", "0.618", "0.786")
TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
         "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}


@dataclass
class VolumeFibSettings:
    mode: str = "ALL_GREEN"
    fast_len: int = 5
    slow_len: int = 20
    signal_len: int = 9
    pred_look: int = 3
    require_prediction: bool = True     # SYNC script: predicted > oscillator
    ema_len: int = 9
    ema_cross_event: bool = False       # False: HA close > EMA (state); True: fresh crossover
    pivot_len: int = 2
    fib_level: str = "0.786"
    fib_source: str = "HA"              # HA candles (SYNC script) or REAL candles
    # exits
    stop_loss_enabled: bool = True
    stop_loss_pct: float = 2.0
    use_trailing: bool = True
    trail_pct: float = 1.5
    use_breakeven: bool = True
    be_trigger_pct: float = 0.35
    use_trailing_tp: bool = True
    ttp_trigger_pct: float = 0.8
    ttp_callback_pct: float = 0.2
    use_ha_exit: bool = True
    ha_exit_consecutive: int = 2
    fib_stop_enabled: bool = True       # only used in FIB_0618 mode (stop at 0.786)

    def validate(self) -> None:
        if str(self.mode).upper() not in MODES:
            raise ValueError("Neplatný režim stratégie Objem + Fib.")
        for name, low, high in (("fast_len", 1, 100), ("slow_len", 2, 200), ("signal_len", 1, 100),
                                ("pred_look", 1, 10), ("ema_len", 2, 100), ("pivot_len", 1, 10),
                                ("ha_exit_consecutive", 1, 3)):
            if not low <= int(getattr(self, name)) <= high:
                raise ValueError(f"{name} musí byť {low} až {high}.")
        if int(self.fast_len) >= int(self.slow_len):
            raise ValueError("Rýchla dĺžka objemu musí byť menšia ako pomalá.")
        if str(self.fib_level) not in FIB_LEVELS:
            raise ValueError("Fibonacciho hladina musí byť 0.5, 0.618 alebo 0.786.")
        if str(self.fib_source).upper() not in {"HA", "REAL"}:
            raise ValueError("Zdroj Fibonacciho hladín musí byť HA alebo REAL.")
        if not (self.stop_loss_enabled or self.use_trailing):
            raise ValueError("Zapni aspoň stop-loss alebo trailing stop – obchod nesmie byť bez ochrany.")


# --------------------------------------------------------------- indicators
def ema(values: list[float], length: int) -> list[float]:
    """TradingView ta.ema: seeded with the first value, alpha = 2 / (len + 1)."""
    alpha = 2.0 / (length + 1)
    out: list[float] = []
    for i, value in enumerate(values):
        out.append(value if i == 0 else alpha * value + (1 - alpha) * out[-1])
    return out


def wma(values: list[float | None], length: int) -> list[float | None]:
    out: list[float | None] = []
    weight_sum = length * (length + 1) / 2
    for i in range(len(values)):
        window = values[i - length + 1:i + 1] if i + 1 >= length else []
        if len(window) < length or any(v is None for v in window):
            out.append(None)
        else:
            out.append(sum(v * (k + 1) for k, v in enumerate(window)) / weight_sum)
    return out


def linreg_slope(values: list[float], length: int) -> list[float | None]:
    """Slope of the least-squares line over the last ``length`` values.

    ta.linreg(x, n, 0) - ta.linreg(x, n, 1) equals this slope for n > 1 and 0
    for n == 1 (the script's own fallback).
    """
    out: list[float | None] = []
    if length <= 1:
        return [0.0 for _ in values]
    xs = list(range(length))
    mean_x = sum(xs) / length
    denom = sum((x - mean_x) ** 2 for x in xs)
    for i in range(len(values)):
        if i + 1 < length:
            out.append(None)
            continue
        window = values[i - length + 1:i + 1]
        mean_y = sum(window) / length
        out.append(sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, window)) / denom)
    return out


def heikin_ashi(candles: list[dict]) -> list[dict]:
    out: list[dict] = []
    for c in candles:
        ha_close = (c["open"] + c["high"] + c["low"] + c["close"]) / 4.0
        ha_open = (c["open"] + c["close"]) / 2.0 if not out else (out[-1]["open"] + out[-1]["close"]) / 2.0
        out.append({"ts": c["ts"], "open": ha_open, "close": ha_close,
                    "high": max(c["high"], ha_open, ha_close), "low": min(c["low"], ha_open, ha_close),
                    "volume": c["volume"]})
    return out


def last_pivots(highs: list[float], lows: list[float], length: int) -> list[tuple[float | None, float | None]]:
    """(lastHigh, lastLow) known at each bar; a pivot is confirmed ``length`` bars later."""
    out = []
    last_high = last_low = None
    for i in range(len(highs)):
        center = i - length
        if center - length >= 0:
            left_h, right_h = highs[center - length:center], highs[center + 1:i + 1]
            if highs[center] > max(left_h) and highs[center] >= max(right_h):
                last_high = highs[center]
            left_l, right_l = lows[center - length:center], lows[center + 1:i + 1]
            if lows[center] < min(left_l) and lows[center] <= min(right_l):
                last_low = lows[center]
        out.append((last_high, last_low))
    return out


def _parse(rows: list) -> list[dict]:
    out = []
    for row in rows:
        try:
            out.append({"ts": int(row[0]), "open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
                        "close": float(row[4]), "volume": float(row[5]),
                        "confirm": str(row[8]) if len(row) > 8 else "1"})
        except (TypeError, ValueError, IndexError):
            continue
    return sorted(out, key=lambda c: c["ts"])


class VolumeFibStrategy:
    """Same interface the AutoTrader uses for APEX: evaluate / mark_buy / mark_sell."""

    STRATEGY_NAME = "BOTKO_VOLUME_FIB_V1"
    STRATEGY_ORDER_CLIENT_ID_PREFIX = "BKS"

    def __init__(self, candle_reader: Callable[[str, str, int], dict],
                 settings: VolumeFibSettings | None = None, state_store=None):
        self.candle_reader = candle_reader
        self.settings = settings or VolumeFibSettings()
        self.state_store = state_store
        self.active_positions: set[str] = set()
        self.entries_filled: dict[str, int] = {}
        self.last_sell_candle: dict[str, str] = {}
        self.last_signal: dict[str, dict] = {}
        self.dust_checker: Callable[[str, Any], bool] | None = None
        if state_store is not None and callable(getattr(state_store, "load_strategy_states", None)):
            for coin, state in state_store.load_strategy_states(self.STRATEGY_NAME).items():
                if state.get("last_sell_candle"):
                    self.last_sell_candle[coin] = str(state["last_sell_candle"])
        self.refresh_active_positions()

    def _sold_on_or_after(self, coin: str, candle_ts: str) -> bool:
        last = self.last_sell_candle.get(coin, "")
        try:
            return bool(last) and int(candle_ts) <= int(last)
        except (TypeError, ValueError):
            return last == candle_ts

    # ----------------------------------------------------------- positions
    def refresh_active_positions(self) -> None:
        reader = getattr(self.state_store, "list_strategy_fill_balances", None)
        if not callable(reader):
            return
        from decimal import Decimal
        active = set()
        for instrument, quantity in reader(self.STRATEGY_ORDER_CLIENT_ID_PREFIX).items():
            amount = Decimal(str(quantity))
            if amount > 0 and not (self.dust_checker and self.dust_checker(str(instrument).upper(), amount)):
                active.add(str(instrument).split("-")[0].upper())
        self.active_positions = active

    def mark_buy(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0].upper()
        self.entries_filled[coin] = 1
        if self.state_store is None:
            self.active_positions.add(coin)
        else:
            self.refresh_active_positions()

    def mark_sell(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0].upper()
        candle_ts = candle_ts or str((self.last_signal.get(coin) or {}).get("signal_candle_ts") or "")
        if candle_ts:
            self.last_sell_candle[coin] = candle_ts
        if self.state_store is None:
            self.active_positions.discard(coin)
        else:
            self.refresh_active_positions()
        self.entries_filled[coin] = 0
        saver = getattr(self.state_store, "save_strategy_state", None)
        if callable(saver):
            saver(self.STRATEGY_NAME, coin, {"last_sell_candle": self.last_sell_candle.get(coin, "")})

    # ---------------------------------------------------------- indicator
    def _candles(self, symbol: str, tf: str) -> list[dict]:
        response = self.candle_reader(symbol, tf, 300)
        if not isinstance(response, dict) or response.get("code") not in (None, "0"):
            return []
        return [c for c in _parse(response.get("data") or []) if c["confirm"] == "1"]

    def indicator(self, candles: list[dict]) -> dict:
        """Compute every series on confirmed candles; returns values for the last bar."""
        s = self.settings
        ha = heikin_ashi(candles)
        direction = [c["volume"] if c["close"] > c["open"] else -c["volume"] for c in ha]
        osc = [f - sl for f, sl in zip(ema(direction, int(s.fast_len)), ema(direction, int(s.slow_len)))]
        sig = ema(osc, int(s.signal_len))
        slope = wma(linreg_slope(osc, int(s.pred_look)), 3)
        ha_close = [c["close"] for c in ha]
        ema_close = ema(ha_close, int(s.ema_len))
        src = ha if str(s.fib_source).upper() == "HA" else candles
        pivots = last_pivots([c["high"] for c in src], [c["low"] for c in src], int(s.pivot_len))
        i = len(candles) - 1
        last_high, last_low = pivots[i]
        fib = {}
        if last_high is not None and last_low is not None:
            rng = last_high - last_low
            fib = {lvl: last_high - rng * float(lvl) for lvl in FIB_LEVELS}
        predicted = osc[i] + slope[i] if slope[i] is not None else None
        bullish = osc[i] > 0 and osc[i] > sig[i]
        if s.require_prediction:
            bullish = bullish and predicted is not None and predicted > osc[i]
        crossover = i >= 1 and osc[i - 1] <= sig[i - 1] and osc[i] > sig[i] and osc[i] > 0
        above_ema = ha_close[i] > ema_close[i]
        ema_ok = (above_ema and i >= 1 and ha_close[i - 1] <= ema_close[i - 1]) if s.ema_cross_event else above_ema
        target = fib.get(str(s.fib_level))
        mode = str(s.mode).upper()
        if mode == "BREAKOUT":
            buy = crossover or (bullish and ema_ok)
        elif mode == "FIB_TOUCH":
            buy = bullish and target is not None and ha_close[i] > target
        elif mode == "FIB_0618":
            buy = (bullish and "0.618" in fib and candles[i]["low"] <= fib["0.618"]
                   and candles[i]["low"] > fib["0.786"])
        else:
            buy = bullish and (crossover or ema_ok)
        reds = 0
        for c in reversed(ha):
            if c["close"] < c["open"]:
                reds += 1
            else:
                break
        return {"buy": bool(buy), "bullish": bool(bullish), "crossover": bool(crossover),
                "above_ema": bool(above_ema), "oscillator": osc[i], "signal_line": sig[i],
                "predicted": predicted, "fib": fib, "fib_target": target,
                "ha_red_streak": reds, "ha_green": ha[i]["close"] >= ha[i]["open"]}

    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        self.settings.validate()
        coin = symbol.split("-")[0].upper()
        tf = str(bar_tf or "15m")
        candles = self._candles(symbol, tf)
        needed = max(int(self.settings.slow_len), int(self.settings.signal_len), int(self.settings.ema_len)) * 3 + 10
        if len(candles) < needed:
            return {"symbol": symbol, "signal": "NO_DATA", "buy": False, "sell": False,
                    "block_reason": "Nedostatok potvrdených sviečok", "signal_candle_ts": "",
                    "price": None, "strategy": "VOLUME_FIB"}
        ind = self.indicator(candles)
        candle_ts = str(candles[-1]["ts"])
        active = coin in self.active_positions
        block = ""
        buy = ind["buy"] and not exit_only_for_active
        if buy and active:
            buy, block = False, "Token už je nakúpený"
        elif buy and self._sold_on_or_after(coin, candle_ts):
            buy, block = False, "Na tejto sviečke bol predaj"
        if active:
            signal = "HOLD"
        elif buy:
            signal = "BUY"
        elif block:
            signal = "BLOCKED"
        else:
            signal = "WAIT"
        parts = ["Objem " + ("SILNÝ" if ind["bullish"] else "SLABÝ")]
        if ind["crossover"]:
            parts.append("prekríženie objemu")
        parts.append("nad EMA" if ind["above_ema"] else "pod EMA")
        if ind["fib_target"] is not None:
            parts.append(f"Fib {self.settings.fib_level} = {ind['fib_target']:.6g}")
        result = {
            "symbol": symbol, "signal": signal, "buy": bool(buy), "sell": False,
            "buy_zone": MODE_LABELS.get(str(self.settings.mode).upper(), "") if buy else "",
            "block_reason": block, "signal_note": " · ".join(parts), "signal_candle_ts": candle_ts,
            "price": candles[-1]["close"], "timeframe": tf, "strategy": "VOLUME_FIB",
            "oscillator": ind["oscillator"], "signal_line": ind["signal_line"],
            "predicted": ind["predicted"], "volume_bullish": ind["bullish"],
            "volume_crossover": ind["crossover"], "above_ema": ind["above_ema"],
            "fib_target": ind["fib_target"], "ha_red_streak": ind["ha_red_streak"],
            "entries_filled": 1 if active else 0, "rsi": None, "rsi_previous": None,
        }
        self.last_signal[coin] = result
        return result

    # --------------------------------------------------------------- exits
    def exit_decision(self, position, bar_tf: str) -> dict:
        """Stateless exit check on the REAL candles that closed after the fill.

        Returns {"reason": str ("" = hold), "candle_ts": str, "live_stop": float | None,
        "detail": dict} - live_stop is the fixed stop-loss for the between-candle check.
        """
        s = self.settings
        entry = float(position.average_entry_price)
        live_stop = entry * (1 - float(s.stop_loss_pct) / 100) if s.stop_loss_enabled else None
        tf = str(bar_tf or "15m")
        tf_ms = TF_MS.get(tf.lower(), 900_000)
        candles = self._candles(position.instrument, tf)
        opened = int(position.opened_at_ms)
        after = [c for c in candles if c["ts"] + tf_ms > opened]
        detail: dict[str, Any] = {"entry": entry, "fixed_stop": live_stop}
        if not after or entry <= 0:
            return {"reason": "", "candle_ts": "", "live_stop": live_stop, "detail": detail}
        last = after[-1]
        candle_ts = str(last["ts"])
        highest = max([entry] + [c["close"] for c in after])
        be_active = s.use_breakeven and any(c["close"] >= entry * (1 + float(s.be_trigger_pct) / 100) for c in after)
        ttp_active = s.use_trailing_tp and any(c["close"] >= entry * (1 + float(s.ttp_trigger_pct) / 100) for c in after)
        trail = highest * (1 - float(s.trail_pct) / 100)
        effective = max(trail, entry) if be_active else trail
        ttp_stop = highest * (1 - float(s.ttp_callback_pct) / 100) if ttp_active else None
        detail.update({"highest_close": highest, "trailing_stop": effective if s.use_trailing else None,
                       "break_even": be_active, "ttp_active": ttp_active, "ttp_stop": ttp_stop})
        close = last["close"]
        reason = ""
        if live_stop is not None and close <= live_stop:
            reason = "STOP_LOSS"
        elif s.use_trailing and close < effective:
            reason = "BE_STOP" if be_active and effective == entry else "TRAILING_STOP"
        elif ttp_stop is not None and close <= ttp_stop:
            reason = "TRAILING_TP"
        else:
            ind = self.indicator(candles) if (s.use_ha_exit or str(s.mode).upper() == "FIB_0618") else None
            if ind and s.use_ha_exit and ind["ha_red_streak"] >= int(s.ha_exit_consecutive):
                reason = "HA_EXIT"
            elif (ind and str(s.mode).upper() == "FIB_0618" and s.fib_stop_enabled
                  and "0.786" in ind["fib"] and last["low"] <= ind["fib"]["0.786"]):
                reason = "FIB_STOP"
        return {"reason": reason, "candle_ts": candle_ts, "live_stop": live_stop, "detail": detail}


def now_ms() -> int:
    return int(time.time() * 1000)
