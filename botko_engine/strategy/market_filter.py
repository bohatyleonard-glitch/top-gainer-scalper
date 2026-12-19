"""Market filter: buy only while BTC is in an up-move.

Applies to every strategy. The bot (and the backtest) checks it right after a
BUY signal, on the last CLOSED BTC candle of the filter timeframe:

* EMA: BTC must close above its EMA,
* HMA: the BTC HMA line must be rising (green).

Otherwise the buy is blocked ("trh padá"). Exits are never affected.
"""
from __future__ import annotations

import bisect
import time
from dataclasses import dataclass
from typing import Any, Callable

from botko_engine.strategy.indicators import ema, hma, parse_okx_candles

FILTER_TIMEFRAMES = ("15m", "30m", "1H", "4H")
FILTER_INDICATORS = ("EMA", "HMA")
FILTER_INSTRUMENT = "BTC-USDC"
TF_MS = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}


def up_flags(closes: list[float], indicator: str, length: int) -> tuple[list[bool | None], list[float | None]]:
    """Per candle: is BTC "up"? (None while the line has too little data)."""
    length = int(length)
    if str(indicator) == "HMA":
        values = hma(closes, length)
        ready = length + int(length ** 0.5) + 2
        ups = [None if i < ready or values[i] is None or values[i - 1] is None else values[i] > values[i - 1]
               for i in range(len(closes))]
        return ups, values
    values = ema(closes, length) if closes else []
    return [c > v if i >= length + 10 else None for i, (c, v) in enumerate(zip(closes, values))], values


@dataclass
class MarketFilterSettings:
    enabled: bool = False
    timeframe: str = "1H"
    ema_len: int = 50                 # length of the line (EMA or HMA)
    instrument: str = FILTER_INSTRUMENT
    indicator: str = "EMA"

    def validate(self) -> None:
        if str(self.timeframe) not in FILTER_TIMEFRAMES:
            raise ValueError("Filter trhu: timeframe musí byť 15m, 30m, 1H alebo 4H.")
        if str(self.indicator) not in FILTER_INDICATORS:
            raise ValueError("Filter trhu: čiara musí byť EMA alebo HMA.")
        if not 5 <= int(self.ema_len) <= 200:
            raise ValueError("Filter trhu: dĺžka čiary musí byť 5 až 200.")

    def label(self) -> str:
        if str(self.indicator) == "HMA":
            return f"BTC HMA {self.ema_len} rastie ({self.timeframe})"
        return f"BTC nad EMA {self.ema_len} ({self.timeframe})"


def trend_from_rows(rows: list, ema_len: int, indicator: str = "EMA") -> dict[str, Any]:
    """rows: OKX candle rows (any order). Uses CLOSED candles only."""
    candles = sorted((c for c in parse_okx_candles(rows) if c["confirm"] == "1"), key=lambda c: c["ts"])
    closes = [c["close"] for c in candles]
    ups, values = up_flags(closes, indicator, int(ema_len))
    if not ups or ups[-1] is None:
        return {"up": None, "close": None, "ema": None, "ts": None}
    return {"up": bool(ups[-1]), "close": closes[-1], "ema": values[-1], "ts": candles[-1]["ts"]}


class MarketFilter:
    CACHE_SEC = 60

    def __init__(self, settings: MarketFilterSettings | None = None, *, clock: Callable[[], float] = time.time,
                 cache_sec: float | None = None):
        self.settings = settings or MarketFilterSettings()
        self.clock = clock
        self.cache_sec = self.CACHE_SEC if cache_sec is None else cache_sec
        self.last: dict[str, Any] | None = None
        self._cache: tuple[float, tuple, dict] | None = None

    def check(self, candle_reader: Callable[[str, str, int], dict]) -> dict[str, Any]:
        """{"ok": bool, "up": bool|None, "reason": str, ...}. Disabled filter is always ok."""
        s = self.settings
        if not s.enabled:
            return {"ok": True, "up": None, "reason": "", "enabled": False}
        key = (s.instrument, s.timeframe, int(s.ema_len), str(s.indicator))
        now = float(self.clock())
        if self._cache and self._cache[1] == key and now - self._cache[0] < self.cache_sec:
            return self._cache[2]
        try:
            response = candle_reader(s.instrument, s.timeframe, 300)
            ok_response = isinstance(response, dict) and response.get("code") in (None, "0")
            rows = (response.get("data") or []) if ok_response else []
            trend = trend_from_rows(rows, int(s.ema_len), str(s.indicator))
        except Exception as exc:   # no data = do not buy (safe side)
            trend = {"up": None, "close": None, "ema": None, "ts": None, "error": type(exc).__name__}
        if trend["up"] is None:
            reason = f"Filter trhu: chýbajú BTC sviečky ({s.timeframe}) – pre istotu nekupujem"
        elif not trend["up"] and str(s.indicator) == "HMA":
            reason = f"Filter trhu: BTC HMA {s.ema_len} ({s.timeframe}) je červená – trh padá, nekupujem"
        elif not trend["up"]:
            reason = f"Filter trhu: BTC je pod EMA {s.ema_len} ({s.timeframe}) – trh padá, nekupujem"
        else:
            reason = ""
        result = {"ok": bool(trend["up"]), "reason": reason, "enabled": True,
                  "timeframe": s.timeframe, "ema_len": int(s.ema_len), "indicator": str(s.indicator), **trend}
        self._cache = (now, key, result)
        self.last = result
        return result


class TrendSeries:
    """Pre-computed filter state over history (for fast what-if in the optimizer)."""

    def __init__(self, rows_oldest_first: list[list], timeframe: str, ema_len: int, indicator: str = "EMA"):
        bar_ms = TF_MS[str(timeframe).lower()]
        closes = [float(r[4]) for r in rows_oldest_first]
        self.timeframe, self.length, self.indicator = str(timeframe), int(ema_len), str(indicator)
        self.close_times = [int(r[0]) + bar_ms for r in rows_oldest_first]
        self.ups = up_flags(closes, self.indicator, self.length)[0]

    def label(self) -> str:
        return self.timeframe if self.indicator == "EMA" else f"{self.timeframe} HMA"

    def up_at(self, ts_ms: int) -> bool | None:
        """State of the last candle that had closed by ``ts_ms``."""
        i = bisect.bisect_right(self.close_times, int(ts_ms)) - 1
        return self.ups[i] if i >= 0 else None
