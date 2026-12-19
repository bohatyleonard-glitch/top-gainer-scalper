"""Two independent trend strategies ported from the owner's TradingView scripts.

PSAR  ("Bjorgum SAR Strategy (Blue=Buy, Red=Sell)")
  BUY  = the Parabolic SAR turns blue (close >= SAR) on a closed candle.
  SELL = the SAR turns red (close < SAR) on a closed candle.
  Optional: T3 Fast > T3 Slow filter for buys, ATR stop-loss / take-profit,
  fixed % stop-loss. SPOT only, so the script's SHORT side is never traded:
  a red SAR only closes the long position.

TREND_PULLBACK ("Botko Trend + spätný pokles")
  BUY  = the pair (and BTC) close above EMA 200 on the higher timeframe (4H),
         price dipped to EMA 50 on the chart timeframe in the last candles and
         the closed candle turns up: green, above EMA 50 and above the previous high.
  SELL = stop under the recent swing low (clamped), an ATR trailing stop once
         the gain reaches 1x the initial risk, or the pair's 4H close drops
         below EMA 200 (trend ended).

HMA   ("BOTKO HMA BUY / SELL")
  BUY  = the HMA turns rising (green) on a closed candle.
  SELL = the HMA turns falling (red) on a closed candle.
  Optional fixed % stop-loss.

Both share the AutoTrader interface of VolumeFibStrategy: evaluate,
exit_decision, mark_buy, mark_sell, refresh_active_positions. Exits are
stateless: every check recomputes from the REAL entry price of the OKX fill and
the candles that closed after it, so a restart never loses anything.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable

from botko_engine.strategy.indicators import (
    SOURCES, atr, ema, heikin_ashi, hma, parse_okx_candles, psar, source, t3,
)

TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
         "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}
CANDLE_TYPES = ("normal", "heikin_ashi")


def hma_state(candles: list[dict], length: int, src: str = "close") -> dict:
    """HMA colour on the last two closed candles: rising = green, falling = red."""
    series = hma(source(candles, src), int(length))
    if len(series) < 3 or series[-1] is None or series[-2] is None or series[-3] is None:
        return {"ready": False, "value": None, "rising": None, "falling": None,
                "turned_up": False, "turned_down": False}
    now, prev, before = series[-1], series[-2], series[-3]
    rising, falling = now > prev, now < prev
    return {"ready": True, "value": now, "rising": rising, "falling": falling,
            "turned_up": rising and not prev > before, "turned_down": falling and not prev < before,
            "series": series}


def extend_chart(chart: list[dict], real_last_close: float, price: float, candle_type: str) -> list[dict]:
    """The chart plus a still-forming candle whose price is now ``price``.

    The forming candle opened at the last close; while the price is under the open
    the low is the price (and the high the open), above it the other way round.
    For Heikin-Ashi the forming HA candle is derived from the last HA candle.
    """
    o = float(real_last_close)
    c = {"ts": chart[-1]["ts"] + 1, "open": o, "high": max(o, price), "low": min(o, price), "close": price,
         "volume": 0.0}
    if candle_type == "heikin_ashi":
        prev = chart[-1]
        ha_open = (prev["open"] + prev["close"]) / 2.0
        ha_close = (c["open"] + c["high"] + c["low"] + c["close"]) / 4.0
        c = {"ts": c["ts"], "open": ha_open, "close": ha_close, "high": max(c["high"], ha_open, ha_close),
             "low": min(c["low"], ha_open, ha_close), "volume": 0.0}
    return chart + [c]


def live_exit_price(chart: list[dict], real_last_close: float, candle_type: str,
                    score: Callable[[list[dict]], float | None]) -> float | None:
    """Price at which the indicator turns red on the FORMING candle.

    ``score(chart)`` is >= 0 while the indicator is green (e.g. HMA now - HMA before).
    The moving averages used here are linear in the newest price, so two trial
    prices give the exact crossing (one per side of the candle open). Returns
    None when it cannot be computed; the bot then sells when the bid is at or
    below the returned price.
    """
    o = float(real_last_close)
    if o <= 0 or not chart:
        return None

    def f(price: float) -> float | None:
        return score(extend_chart(chart, o, price, candle_type))

    at_open = f(o)
    if at_open is None:
        return None
    step = o * 0.05
    if at_open < 0:                        # red even at the open: the crossing is above it
        above = f(o + step)
        if above is None or above <= at_open:
            return o
        return o + (-at_open) * step / (above - at_open)
    below = f(o - step)
    if below is None or below >= at_open:
        return None
    price = o - at_open * step / (at_open - below)
    return price if price > 0 else None


def _check_take_profit(settings) -> None:
    if settings.take_profit_enabled and not 0.2 <= float(settings.take_profit_pct) <= 50:
        raise ValueError("Predaj pri zisku musí byť 0.2 až 50 %.")


def take_profit_level(settings, entry: float) -> float | None:
    """Fixed take-profit price: entry + X % (None when switched off)."""
    if not getattr(settings, "take_profit_enabled", False) or entry <= 0:
        return None
    return entry * (1 + float(settings.take_profit_pct) / 100)


@dataclass
class PsarSettings:
    start: float = 0.043
    increment: float = 0.043
    maximum: float = 0.34
    candle_type: str = "normal"
    exit_on_red: bool = True
    t3_filter: bool = False           # buy only while T3 Fast > T3 Slow (script draws it only)
    t3_fast_len: int = 5
    t3_slow_len: int = 8
    t3_alpha: float = 0.7
    use_atr_risk: bool = False        # script: "Pouzit fixny ATR Stop-Loss / Take-Profit"
    atr_len: int = 14
    atr_sl_mult: float = 1.5
    atr_tp_mult: float = 3.0
    stop_loss_enabled: bool = True
    stop_loss_pct: float = 2.0
    take_profit_enabled: bool = False  # sell as soon as the price is X % above the entry
    take_profit_pct: float = 1.5

    def validate(self) -> None:
        _check_take_profit(self)
        if not 0.001 <= float(self.start) <= 0.5 or not 0.001 <= float(self.increment) <= 0.5:
            raise ValueError("SAR štart a krok musia byť 0.001 až 0.5.")
        if not float(self.start) <= float(self.maximum) <= 1:
            raise ValueError("SAR maximum musí byť aspoň štart a najviac 1.")
        if str(self.candle_type) not in CANDLE_TYPES:
            raise ValueError("Typ sviečok musí byť normal alebo heikin_ashi.")
        if not 1 <= int(self.t3_fast_len) <= 50 or not 1 <= int(self.t3_slow_len) <= 50:
            raise ValueError("T3 dĺžky musia byť 1 až 50.")
        if not 0 <= float(self.t3_alpha) <= 1:
            raise ValueError("T3 alpha musí byť 0 až 1.")
        if not 1 <= int(self.atr_len) <= 100:
            raise ValueError("ATR dĺžka musí byť 1 až 100.")
        if not (self.exit_on_red or self.stop_loss_enabled or self.use_atr_risk):
            raise ValueError("SAR: zapni aspoň predaj pri červenom SAR, stop-loss alebo ATR stop – "
                             "obchod nesmie byť bez ochrany.")


@dataclass
class HmaSettings:
    length: int = 24
    src: str = "close"
    candle_type: str = "normal"
    exit_on_red: bool = True
    exit_live: bool = True           # sell as soon as the HMA turns red on the forming candle
    stop_loss_enabled: bool = True
    stop_loss_pct: float = 2.0
    take_profit_enabled: bool = False
    take_profit_pct: float = 1.5

    def validate(self) -> None:
        _check_take_profit(self)
        if not 2 <= int(self.length) <= 200:
            raise ValueError("HMA dĺžka musí byť 2 až 200.")
        if str(self.src) not in SOURCES:
            raise ValueError("HMA zdroj musí byť close, hl2, hlc3 alebo ohlc4.")
        if str(self.candle_type) not in CANDLE_TYPES:
            raise ValueError("Typ sviečok musí byť normal alebo heikin_ashi.")
        if not (self.exit_on_red or self.exit_live or self.stop_loss_enabled):
            raise ValueError("HMA: zapni aspoň predaj pri červenej HMA alebo stop-loss – "
                             "obchod nesmie byť bez ochrany.")


class _TrendStrategy:
    STRATEGY_NAME = ""
    STRATEGY_KEY = ""
    STRATEGY_ORDER_CLIENT_ID_PREFIX = "BKS"

    def __init__(self, candle_reader: Callable[[str, str, int], dict], settings=None, state_store=None):
        self.candle_reader = candle_reader
        self.settings = settings or self.default_settings()
        self.state_store = state_store
        self.active_positions: set[str] = set()
        self.last_sell_candle: dict[str, str] = {}
        self.last_signal: dict[str, dict] = {}
        self.dust_checker: Callable[[str, Any], bool] | None = None
        if state_store is not None and callable(getattr(state_store, "load_strategy_states", None)):
            for coin, state in state_store.load_strategy_states(self.STRATEGY_NAME).items():
                if state.get("last_sell_candle"):
                    self.last_sell_candle[coin] = str(state["last_sell_candle"])
        self.refresh_active_positions()

    @staticmethod
    def default_settings():  # pragma: no cover - overridden
        raise NotImplementedError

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
        active = set()
        for instrument, quantity in reader(self.STRATEGY_ORDER_CLIENT_ID_PREFIX).items():
            amount = Decimal(str(quantity))
            if amount > 0 and not (self.dust_checker and self.dust_checker(str(instrument).upper(), amount)):
                active.add(str(instrument).split("-")[0].upper())
        self.active_positions = active

    def mark_buy(self, symbol: str, candle_ts: str = "") -> None:
        coin = symbol.split("-")[0].upper()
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
        saver = getattr(self.state_store, "save_strategy_state", None)
        if callable(saver):
            saver(self.STRATEGY_NAME, coin, {"last_sell_candle": self.last_sell_candle.get(coin, "")})

    # ------------------------------------------------------------- candles
    def _candles(self, symbol: str, tf: str) -> list[dict]:
        response = self.candle_reader(symbol, tf, 300)
        if not isinstance(response, dict) or response.get("code") not in (None, "0"):
            return []
        return [c for c in parse_okx_candles(response.get("data") or []) if c["confirm"] == "1"]

    def _chart(self, real: list[dict]) -> list[dict]:
        return heikin_ashi(real) if str(self.settings.candle_type) == "heikin_ashi" else real

    # ---------------------------------------------------------- interface
    def _min_candles(self) -> int:  # pragma: no cover - overridden
        raise NotImplementedError

    def _signals(self, chart: list[dict]) -> dict:  # pragma: no cover - overridden
        raise NotImplementedError

    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        self.settings.validate()
        coin = symbol.split("-")[0].upper()
        tf = str(bar_tf or "15m")
        real = self._candles(symbol, tf)
        if len(real) < self._min_candles():
            return {"symbol": symbol, "signal": "NO_DATA", "buy": False, "sell": False,
                    "block_reason": "Nedostatok potvrdených sviečok", "signal_candle_ts": "",
                    "price": None, "strategy": self.STRATEGY_KEY, "rsi": None, "rsi_previous": None}
        ind = self._signals(self._chart(real))
        candle_ts = str(real[-1]["ts"])
        active = coin in self.active_positions
        block = ""
        buy = bool(ind["buy"]) and not exit_only_for_active
        if buy and active:
            buy, block = False, "Token už je nakúpený"
        elif buy and self._sold_on_or_after(coin, candle_ts):
            buy, block = False, "Na tejto sviečke bol predaj"
        elif ind.get("block"):
            buy, block = False, ind["block"]
        signal = "HOLD" if active else ("BUY" if buy else ("BLOCKED" if block else "WAIT"))
        result = {"symbol": symbol, "signal": signal, "buy": buy, "sell": False,
                  "buy_zone": ind.get("buy_label", "") if buy else "", "block_reason": block,
                  "signal_note": ind.get("note", ""), "signal_candle_ts": candle_ts,
                  "price": real[-1]["close"], "timeframe": tf, "strategy": self.STRATEGY_KEY,
                  "entries_filled": 1 if active else 0, "rsi": None, "rsi_previous": None,
                  **ind.get("scanner", {})}
        self.last_signal[coin] = result
        return result

    def _after_fill(self, candles: list[dict], position, tf: str) -> list[int]:
        tf_ms = TF_MS.get(tf.lower(), 900_000)
        opened = int(position.opened_at_ms)
        return [i for i, c in enumerate(candles) if c["ts"] + tf_ms > opened]

    def _pct_stop(self, entry: float) -> float | None:
        s = self.settings
        return entry * (1 - float(s.stop_loss_pct) / 100) if s.stop_loss_enabled else None


class PsarStrategy(_TrendStrategy):
    STRATEGY_NAME = "BOTKO_PSAR_V1"
    STRATEGY_KEY = "PSAR"

    @staticmethod
    def default_settings() -> PsarSettings:
        return PsarSettings()

    def _min_candles(self) -> int:
        s = self.settings
        # OKX returns at most 300 candles; every bound stays well below that.
        return min(250, max(30, int(s.atr_len) * 2 + 5 if s.use_atr_risk else 0,
                            int(s.t3_slow_len) * 4 + 10 if s.t3_filter else 0))

    def series(self, chart: list[dict]) -> dict:
        s = self.settings
        highs, lows, closes = [c["high"] for c in chart], [c["low"] for c in chart], [c["close"] for c in chart]
        sar = psar(highs, lows, closes, float(s.start), float(s.increment), float(s.maximum))
        bull = [None if v is None else closes[i] >= v for i, v in enumerate(sar)]
        return {"sar": sar, "bull": bull, "closes": closes, "highs": highs, "lows": lows}

    def _signals(self, chart: list[dict]) -> dict:
        s = self.settings
        data = self.series(chart)
        sar, bull = data["sar"], data["bull"]
        now, prev = bull[-1], bull[-2]
        turned_up = bool(now) and prev is False
        # T3 is always computed for the scanner; it blocks buys only with t3_filter on.
        fast = t3(data["closes"], int(s.t3_fast_len), float(s.t3_alpha))
        slow = t3(data["closes"], int(s.t3_slow_len), float(s.t3_alpha))
        t3_bull = fast[-1] > slow[-1]
        block = ""
        if turned_up and s.t3_filter and not t3_bull:
            block = "T3 filter: rýchla T3 je pod pomalou"
        note = f"SAR {'MODRÝ (pod cenou)' if now else 'ČERVENÝ (nad cenou)'} = {sar[-1]:.6g}"
        if turned_up:
            note += " · práve sa otočil na modrý"
        return {"buy": turned_up, "block": block, "buy_label": "SAR modrý", "note": note,
                "scanner": {"sar_bull": bool(now), "sar_value": sar[-1], "sar_turned": turned_up,
                            "t3_bull": t3_bull}}

    def exit_decision(self, position, bar_tf: str) -> dict:
        s = self.settings
        entry = float(position.average_entry_price)
        tf = str(bar_tf or "15m")
        real = self._candles(position.instrument, tf)
        pct_stop = self._pct_stop(entry)
        atr_stop = atr_tp = None
        detail: dict[str, Any] = {"entry": entry, "fixed_stop": pct_stop}
        if entry <= 0 or len(real) < 3:
            return {"reason": "", "candle_ts": "", "live_stop": pct_stop,
                    "live_take_profit": take_profit_level(s, entry), "detail": detail}
        chart = self._chart(real)
        after = self._after_fill(real, position, tf)
        if s.use_atr_risk:
            # ATR of the signal candle = last candle that closed before the fill.
            signal_index = (after[0] - 1) if after else len(real) - 1
            atr_series = atr([c["high"] for c in chart], [c["low"] for c in chart],
                             [c["close"] for c in chart], int(s.atr_len))
            value = atr_series[signal_index] if signal_index >= 0 else None
            if value is not None:
                atr_stop = entry - value * float(s.atr_sl_mult)
                atr_tp = entry + value * float(s.atr_tp_mult)
        stops = [v for v in (pct_stop, atr_stop) if v is not None]
        live_stop = max(stops) if stops else None
        fixed_tp = take_profit_level(s, entry)
        if fixed_tp is not None:
            atr_tp = fixed_tp if atr_tp is None else min(atr_tp, fixed_tp)
        detail.update({"atr_stop": atr_stop, "atr_take_profit": atr_tp, "live_stop": live_stop})
        if not after:
            return {"reason": "", "candle_ts": "", "live_stop": live_stop,
                    "live_take_profit": atr_tp, "detail": detail}
        candle_ts = str(real[-1]["ts"])
        close = real[-1]["close"]
        reason = ""
        if pct_stop is not None and close <= pct_stop:
            reason = "STOP_LOSS"
        elif atr_stop is not None and close <= atr_stop:
            reason = "ATR_STOP"
        elif s.exit_on_red:
            bull = self.series(chart)["bull"]
            if any(bull[i] is False for i in after):
                reason = "SAR_RED"
        return {"reason": reason, "candle_ts": candle_ts, "live_stop": live_stop,
                "live_take_profit": atr_tp, "detail": detail}


class HmaStrategy(_TrendStrategy):
    STRATEGY_NAME = "BOTKO_HMA_V1"
    STRATEGY_KEY = "HMA"

    @staticmethod
    def default_settings() -> HmaSettings:
        return HmaSettings()

    def _min_candles(self) -> int:
        length = int(self.settings.length)
        return length + int(length ** 0.5) + 5   # HMA(200) needs ~219 of the 300 OKX candles

    def _signals(self, chart: list[dict]) -> dict:
        s = self.settings
        st = hma_state(chart, int(s.length), str(s.src))
        if not st["ready"]:
            return {"buy": False, "block": "HMA ešte nemá dosť dát", "note": "",
                    "scanner": {"hma_rising": None, "hma_value": None}}
        note = f"HMA({s.length}) {'ZELENÁ (rastie)' if st['rising'] else 'ČERVENÁ (klesá)'} = {st['value']:.6g}"
        if st["turned_up"]:
            note += " · práve sa otočila na zelenú"
        return {"buy": st["turned_up"], "buy_label": "HMA zelená", "note": note,
                "scanner": {"hma_rising": bool(st["rising"]), "hma_value": st["value"],
                            "hma_turned": st["turned_up"]}}

    def exit_decision(self, position, bar_tf: str) -> dict:
        s = self.settings
        entry = float(position.average_entry_price)
        tf = str(bar_tf or "15m")
        real = self._candles(position.instrument, tf)
        pct_stop = self._pct_stop(entry)
        detail: dict[str, Any] = {"entry": entry, "fixed_stop": pct_stop}
        live_exit = self._live_exit(real) if s.exit_live and entry > 0 and len(real) >= 3 else None
        detail["live_exit_below"] = live_exit
        base = {"live_stop": pct_stop, "live_exit_below": live_exit, "live_exit_reason": "HMA_RED_LIVE",
                "live_take_profit": take_profit_level(s, entry), "detail": detail}
        after = self._after_fill(real, position, tf)
        if entry <= 0 or not after:
            return {"reason": "", "candle_ts": str(real[-1]["ts"]) if real else "", **base}
        candle_ts = str(real[-1]["ts"])
        reason = ""
        if pct_stop is not None and real[-1]["close"] <= pct_stop:
            reason = "STOP_LOSS"
        elif s.exit_on_red or s.exit_live:
            series = hma(source(self._chart(real), str(s.src)), int(s.length))
            if any(i >= 1 and series[i] is not None and series[i - 1] is not None and series[i] < series[i - 1]
                   for i in after):
                reason = "HMA_RED"
        return {"reason": reason, "candle_ts": candle_ts, **base}

    def _live_exit(self, real: list[dict]) -> float | None:
        s = self.settings
        length = int(s.length)
        # HMA only looks back len + sqrt(len) candles; Heikin-Ashi needs the whole history.
        keep = len(real) if s.candle_type == "heikin_ashi" else length + int(length ** 0.5) + 6
        chart = self._chart(real)[-keep:]

        def score(c: list[dict]) -> float | None:
            series = hma(source(c, str(s.src)), length)
            if series[-1] is None or series[-2] is None:
                return None
            return series[-1] - series[-2]
        return live_exit_price(chart, real[-1]["close"], str(s.candle_type), score)


HTF_CHOICES = ("1H", "2H", "4H")
BTC_INSTRUMENT = "BTC-USDC"


@dataclass
class TrendPullbackSettings:
    htf: str = "4H"
    trend_len: int = 200
    use_btc: bool = True
    fast_len: int = 50
    touch_pct: float = 0.3
    lookback: int = 3
    swing_len: int = 10
    min_sl_pct: float = 1.5
    max_sl_pct: float = 4.0
    trail_r: float = 1.0
    atr_len: int = 14
    atr_mult: float = 4.0
    exit_on_trend_end: bool = True
    candle_type: str = "normal"   # pullback logic uses real candles only

    def validate(self) -> None:
        if str(self.htf) not in HTF_CHOICES:
            raise ValueError("Timeframe trendu musí byť 1H, 2H alebo 4H.")
        if not 20 <= int(self.trend_len) <= 250:
            raise ValueError("EMA trendu musí byť 20 až 250 (OKX dá 300 sviečok).")
        if not 5 <= int(self.fast_len) <= 200:
            raise ValueError("EMA pre spätný pokles musí byť 5 až 200.")
        if not 0 <= float(self.touch_pct) <= 3:
            raise ValueError("Tolerancia dotyku EMA musí byť 0 až 3 %.")
        if not 1 <= int(self.lookback) <= 20 or not 2 <= int(self.swing_len) <= 50:
            raise ValueError("Počet sviečok pre dotyk 1 až 20, pre dno 2 až 50.")
        if not 0.3 <= float(self.min_sl_pct) <= float(self.max_sl_pct) <= 15:
            raise ValueError("Stop-loss: najmenší 0.3 %, najväčší 15 % a najmenší ≤ najväčší.")
        if not 0 <= float(self.trail_r) <= 10 or not 0.5 <= float(self.atr_mult) <= 10:
            raise ValueError("Posuvný stop: štart 0 až 10 × riziko, ATR násobok 0.5 až 10.")
        if not 2 <= int(self.atr_len) <= 100:
            raise ValueError("ATR dĺžka musí byť 2 až 100.")


class TrendPullbackStrategy(_TrendStrategy):
    """Buy pullbacks to EMA 50 only while the higher timeframe (and BTC) trend is up."""
    STRATEGY_NAME = "BOTKO_TREND_PULLBACK_V1"
    STRATEGY_KEY = "TREND_PULLBACK"
    HTF_CACHE_SEC = 60

    def __init__(self, *args, **kwargs):
        self.clock = time.time
        self._htf_cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self._symbol = ""
        super().__init__(*args, **kwargs)

    @staticmethod
    def default_settings() -> TrendPullbackSettings:
        return TrendPullbackSettings()

    def extra_feeds(self, instrument: str) -> list[tuple[str, str]]:
        """Other candle series this strategy reads (the backtest downloads them)."""
        s = self.settings
        feeds = [(instrument.upper(), str(s.htf))]
        if s.use_btc and instrument.upper() != BTC_INSTRUMENT:
            feeds.append((BTC_INSTRUMENT, str(s.htf)))
        return feeds

    def _min_candles(self) -> int:
        s = self.settings
        return min(250, max(int(s.fast_len), int(s.swing_len), int(s.atr_len), int(s.lookback)) + 5)

    def htf_trend(self, symbol: str) -> dict:
        """Last CLOSED higher-timeframe candle above its EMA (no look-ahead)."""
        s = self.settings
        key = (symbol.upper(), str(s.htf))
        now = float(self.clock())
        cached = self._htf_cache.get(key)
        if cached and now - cached[0] < self.HTF_CACHE_SEC and cached[1].get("len") == int(s.trend_len):
            return cached[1]
        candles = self._candles(symbol, str(s.htf))
        if len(candles) < int(s.trend_len) + 20:
            out = {"up": None, "ema": None, "close": None, "ts": None, "len": int(s.trend_len)}
        else:
            closes = [c["close"] for c in candles]
            value = ema(closes, int(s.trend_len))[-1]
            out = {"up": closes[-1] > value, "ema": value, "close": closes[-1], "ts": candles[-1]["ts"],
                   "len": int(s.trend_len)}
        self._htf_cache[key] = (now, out)
        return out

    def evaluate(self, symbol: str, bar_tf: str = "15m", *, exit_only_for_active: bool = False) -> dict:
        self._symbol = symbol
        return super().evaluate(symbol, bar_tf, exit_only_for_active=exit_only_for_active)

    def _signals(self, chart: list[dict]) -> dict:
        s = self.settings
        closes = [c["close"] for c in chart]
        fast = ema(closes, int(s.fast_len))[-1]
        last, prev = chart[-1], chart[-2]
        low_recent = min(c["low"] for c in chart[-int(s.lookback):])
        touched = low_recent <= fast * (1 + float(s.touch_pct) / 100)
        reversal = last["close"] > fast and last["close"] > last["open"] and last["close"] > prev["high"]
        pair = self.htf_trend(self._symbol) if self._symbol else {"up": None}
        btc = self.htf_trend(BTC_INSTRUMENT) if s.use_btc and self._symbol.upper() != BTC_INSTRUMENT \
            else {"up": True}
        buy = touched and reversal
        block = ""
        if pair["up"] is None or btc["up"] is None:
            block = f"Chýbajú {s.htf} sviečky pre trend"
        elif not pair["up"]:
            block = f"Trend {s.htf}: pár je pod EMA {s.trend_len}"
        elif not btc["up"]:
            block = f"BTC na {s.htf} je pod EMA {s.trend_len} – trh padá"
        trend_txt = {True: "RASTIE", False: "PADÁ", None: "—"}
        note = (f"Trend {s.htf}: pár {trend_txt[pair['up']]}"
                + (f", BTC {trend_txt[btc['up']]}" if s.use_btc else "")
                + f" · EMA {s.fast_len} = {fast:.6g}"
                + (" · dotyk EMA" if touched else "") + (" · otočenie hore" if reversal else ""))
        return {"buy": buy, "block": block, "buy_label": "Trend + pokles", "note": note,
                "scanner": {"tp_pair_up": pair["up"], "tp_btc_up": btc["up"], "tp_touched": touched,
                            "tp_reversal": reversal, "tp_ema_fast": fast}}

    def _initial_stop(self, real: list[dict], entry: float, signal_index: int) -> float:
        s = self.settings
        if signal_index < 1:
            return entry * (1 - float(s.max_sl_pct) / 100)
        window = real[max(0, signal_index - int(s.swing_len) + 1):signal_index + 1]
        swing = min(c["low"] for c in window)
        pct = min(max((entry - swing) / entry * 100, float(s.min_sl_pct)), float(s.max_sl_pct))
        return entry * (1 - pct / 100)

    def exit_decision(self, position, bar_tf: str) -> dict:
        s = self.settings
        entry = float(position.average_entry_price)
        tf = str(bar_tf or "15m")
        real = self._candles(position.instrument, tf)
        if entry <= 0 or len(real) < 3:
            fallback = entry * (1 - float(s.max_sl_pct) / 100) if entry > 0 else None
            return {"reason": "", "candle_ts": "", "live_stop": fallback, "detail": {"entry": entry}}
        after = self._after_fill(real, position, tf)
        signal_index = (after[0] - 1) if after else len(real) - 1
        stop = self._initial_stop(real, entry, signal_index)
        risk = entry - stop
        trail = None
        peak = None
        if after:
            atr_series = atr([c["high"] for c in real], [c["low"] for c in real],
                             [c["close"] for c in real], int(s.atr_len))
            for i in after:
                peak = real[i]["high"] if peak is None else max(peak, real[i]["high"])
                value = atr_series[i]
                if value is not None and peak - entry >= float(s.trail_r) * risk:
                    level = peak - float(s.atr_mult) * value
                    trail = level if trail is None else max(trail, level)
        live_stop = max(stop, trail) if trail is not None else stop
        detail = {"entry": entry, "initial_stop": stop, "trailing_stop": trail, "peak": peak,
                  "live_stop": live_stop}
        if not after:
            return {"reason": "", "candle_ts": "", "live_stop": live_stop, "detail": detail}
        candle_ts = str(real[-1]["ts"])
        reason = ""
        if real[-1]["close"] <= live_stop:
            reason = "TRAILING_STOP" if trail is not None and trail >= stop else "STOP_LOSS"
        elif s.exit_on_trend_end:
            trend = self.htf_trend(position.instrument)
            htf_ms = TF_MS.get(str(s.htf).lower(), 14_400_000)
            if trend["up"] is False and trend["ts"] is not None \
                    and int(trend["ts"]) + htf_ms > int(position.opened_at_ms):
                reason = "TREND_END"
        return {"reason": reason, "candle_ts": candle_ts, "live_stop": live_stop, "detail": detail}


T3_SIGNALS = ("FILL", "FAST")


@dataclass
class T3Settings:
    """T3 Bjorgum: buy when T3 turns blue on a closed candle, sell when it turns red."""
    fast_len: int = 5
    slow_len: int = 8
    alpha: float = 0.7
    signal: str = "FILL"              # FILL = fast T3 above slow T3 (blue fill); FAST = fast T3 rising
    candle_type: str = "normal"
    exit_on_red: bool = True          # red on a closed candle
    exit_live: bool = True            # red already on the forming candle
    stop_loss_enabled: bool = True
    stop_loss_pct: float = 2.0
    take_profit_enabled: bool = False
    take_profit_pct: float = 1.5

    def validate(self) -> None:
        _check_take_profit(self)
        if not 1 <= int(self.fast_len) <= 50 or not 1 <= int(self.slow_len) <= 50:
            raise ValueError("T3 dĺžky musia byť 1 až 50.")
        if str(self.signal) == "FILL" and int(self.fast_len) >= int(self.slow_len):
            raise ValueError("T3: rýchla dĺžka musí byť menšia ako pomalá.")
        if not 0 <= float(self.alpha) <= 1:
            raise ValueError("T3 alpha musí byť 0 až 1.")
        if str(self.signal) not in T3_SIGNALS:
            raise ValueError("T3 signál musí byť FILL alebo FAST.")
        if str(self.candle_type) not in CANDLE_TYPES:
            raise ValueError("Typ sviečok musí byť normal alebo heikin_ashi.")
        if not (self.exit_on_red or self.exit_live or self.stop_loss_enabled):
            raise ValueError("T3: zapni aspoň predaj pri červenej T3 alebo stop-loss – obchod nesmie byť bez ochrany.")


class T3Strategy(_TrendStrategy):
    """T3 Bjorgum. One position per pair; after a sale a new buy needs a new
    red -> blue turn on a closed candle (a new cycle)."""
    STRATEGY_NAME = "BOTKO_T3_V1"
    STRATEGY_KEY = "T3"

    @staticmethod
    def default_settings() -> T3Settings:
        return T3Settings()

    def _min_candles(self) -> int:
        return min(250, max(40, int(self.settings.slow_len) * 6 + 20))

    def score_series(self, chart: list[dict]) -> list[float]:
        """>= 0 = blue (buy side), < 0 = red, per candle."""
        s = self.settings
        closes = [c["close"] for c in chart]
        fast = t3(closes, int(s.fast_len), float(s.alpha))
        if str(s.signal) == "FAST":
            return [0.0] + [fast[i] - fast[i - 1] for i in range(1, len(fast))]
        slow = t3(closes, int(s.slow_len), float(s.alpha))
        return [a - b for a, b in zip(fast, slow)]

    def _signals(self, chart: list[dict]) -> dict:
        sc = self.score_series(chart)
        now, prev = sc[-1], sc[-2]
        blue = now > 0
        turned_up = blue and not prev > 0
        what = "rýchla nad pomalou" if str(self.settings.signal) == "FILL" else "rýchla T3 rastie"
        note = f"T3 {'MODRÁ' if blue else 'ČERVENÁ'} ({what})"
        if turned_up:
            note += " · práve sa otočila na modrú"
        return {"buy": turned_up, "buy_label": "T3 modrá", "note": note,
                "scanner": {"t3_bull": blue, "t3_turned": turned_up}}

    def exit_decision(self, position, bar_tf: str) -> dict:
        s = self.settings
        entry = float(position.average_entry_price)
        tf = str(bar_tf or "15m")
        real = self._candles(position.instrument, tf)
        pct_stop = self._pct_stop(entry)
        detail: dict[str, Any] = {"entry": entry, "fixed_stop": pct_stop}
        live_exit = None
        if s.exit_live and entry > 0 and len(real) >= 3:
            chart = self._chart(real)
            live_exit = live_exit_price(chart, real[-1]["close"], str(s.candle_type),
                                        lambda c: self.score_series(c)[-1])
        detail["live_exit_below"] = live_exit
        base = {"live_stop": pct_stop, "live_exit_below": live_exit, "live_exit_reason": "T3_RED_LIVE",
                "live_take_profit": take_profit_level(s, entry), "detail": detail}
        after = self._after_fill(real, position, tf)
        if entry <= 0 or not after:
            return {"reason": "", "candle_ts": str(real[-1]["ts"]) if real else "", **base}
        reason = ""
        if pct_stop is not None and real[-1]["close"] <= pct_stop:
            reason = "STOP_LOSS"
        elif s.exit_on_red or s.exit_live:
            sc = self.score_series(self._chart(real))
            if any(sc[i] <= 0 for i in after):
                reason = "T3_RED"
        return {"reason": reason, "candle_ts": str(real[-1]["ts"]), **base}
