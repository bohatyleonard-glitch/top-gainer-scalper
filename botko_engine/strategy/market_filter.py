"""Market filter: buy only while BTC trades above its EMA on a short timeframe.

Applies to every strategy. The bot (and the backtest) checks it right after a
BUY signal: when the last CLOSED BTC candle on the filter timeframe closes below
its EMA, the buy is blocked ("trh padá"). Exits are never affected.
"""
from __future__ import annotations

import bisect
import time
from dataclasses import dataclass
from typing import Any, Callable

from botko_engine.strategy.indicators import ema, parse_okx_candles

FILTER_TIMEFRAMES = ("15m", "30m", "1H")
FILTER_INSTRUMENT = "BTC-USDC"
TF_MS = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000}


@dataclass
class MarketFilterSettings:
    enabled: bool = False
    timeframe: str = "1H"
    ema_len: int = 50
    instrument: str = FILTER_INSTRUMENT

    def validate(self) -> None:
        if str(self.timeframe) not in FILTER_TIMEFRAMES:
            raise ValueError("Filter trhu: timeframe musí byť 15m, 30m alebo 1H.")
        if not 5 <= int(self.ema_len) <= 200:
            raise ValueError("Filter trhu: EMA musí byť 5 až 200.")

    def label(self) -> str:
        return f"BTC nad EMA {self.ema_len} ({self.timeframe})"


def trend_from_rows(rows: list, ema_len: int) -> dict[str, Any]:
    """rows: OKX candle rows (any order). Uses CLOSED candles only."""
    candles = sorted((c for c in parse_okx_candles(rows) if c["confirm"] == "1"), key=lambda c: c["ts"])
    if len(candles) < int(ema_len) + 10:
        return {"up": None, "close": None, "ema": None, "ts": None}
    closes = [c["close"] for c in candles]
    value = ema(closes, int(ema_len))[-1]
    return {"up": closes[-1] > value, "close": closes[-1], "ema": value, "ts": candles[-1]["ts"]}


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
        key = (s.instrument, s.timeframe, int(s.ema_len))
        now = float(self.clock())
        if self._cache and self._cache[1] == key and now - self._cache[0] < self.cache_sec:
            return self._cache[2]
        try:
            response = candle_reader(s.instrument, s.timeframe, 300)
            ok_response = isinstance(response, dict) and response.get("code") in (None, "0")
            rows = (response.get("data") or []) if ok_response else []
            trend = trend_from_rows(rows, int(s.ema_len))
        except Exception as exc:   # no data = do not buy (safe side)
            trend = {"up": None, "close": None, "ema": None, "ts": None, "error": type(exc).__name__}
        if trend["up"] is None:
            reason = f"Filter trhu: chýbajú BTC sviečky ({s.timeframe}) – pre istotu nekupujem"
        elif not trend["up"]:
            reason = f"Filter trhu: BTC je pod EMA {s.ema_len} ({s.timeframe}) – trh padá, nekupujem"
        else:
            reason = ""
        result = {"ok": bool(trend["up"]), "reason": reason, "enabled": True,
                  "timeframe": s.timeframe, "ema_len": int(s.ema_len), **trend}
        self._cache = (now, key, result)
        self.last = result
        return result


class TrendSeries:
    """Pre-computed filter state over history (for fast what-if in the optimizer)."""

    def __init__(self, rows_oldest_first: list[list], timeframe: str, ema_len: int):
        bar_ms = TF_MS[str(timeframe).lower()]
        closes = [float(r[4]) for r in rows_oldest_first]
        values = ema(closes, int(ema_len)) if closes else []
        self.close_times = [int(r[0]) + bar_ms for r in rows_oldest_first]
        self.ups = [c > v if i >= int(ema_len) + 10 else None for i, (c, v) in enumerate(zip(closes, values))]

    def up_at(self, ts_ms: int) -> bool | None:
        """State of the last candle that had closed by ``ts_ms``."""
        i = bisect.bisect_right(self.close_times, int(ts_ms)) - 1
        return self.ups[i] if i >= 0 else None
