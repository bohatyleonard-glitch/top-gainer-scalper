"""Chop filter ("poistka proti píle"): no buys while the pair moves sideways.

Applies to every strategy. Right after a BUY signal the bot measures the trend
strength of the PAIR on the bot's own timeframe with ADX on the last CLOSED
candles. ADX under the limit (e.g. 20) = no trend, the price only wobbles up
and down and trend strategies buy and sell at a small loss again and again
("píla"), so the buy is skipped. Exits are never affected.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from typing import Any, Callable

from botko_engine.strategy.indicators import adx, parse_okx_candles

TF_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
         "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}


@dataclass
class ChopFilterSettings:
    enabled: bool = False
    length: int = 14
    min_adx: float = 20.0

    def validate(self) -> None:
        if not 5 <= int(self.length) <= 50:
            raise ValueError("Poistka proti píle: dĺžka ADX musí byť 5 až 50.")
        if not 5 <= float(self.min_adx) <= 60:
            raise ValueError("Poistka proti píle: hranica ADX musí byť 5 až 60.")

    def label(self) -> str:
        return f"ADX {self.length} aspoň {float(self.min_adx):g}"


def adx_from_rows(rows: list, length: int) -> dict[str, Any]:
    """rows: OKX candle rows (any order); CLOSED candles only."""
    candles = sorted((c for c in parse_okx_candles(rows) if c["confirm"] == "1"), key=lambda c: c["ts"])
    if len(candles) < int(length) * 3:
        return {"adx": None, "ts": None}
    values = adx([c["high"] for c in candles], [c["low"] for c in candles], [c["close"] for c in candles],
                 int(length))
    return {"adx": values[-1], "ts": candles[-1]["ts"]}


def check(settings: ChopFilterSettings, candle_reader: Callable[[str, str, int], dict],
          instrument: str, timeframe: str) -> dict[str, Any]:
    """{"ok": bool, "adx": float|None, "reason": str}. Disabled = always ok."""
    if not settings.enabled:
        return {"ok": True, "adx": None, "reason": "", "enabled": False}
    try:
        response = candle_reader(instrument, timeframe, 300)
        ok_response = isinstance(response, dict) and response.get("code") in (None, "0")
        state = adx_from_rows((response.get("data") or []) if ok_response else [], int(settings.length))
    except Exception as exc:   # no data = do not buy (safe side)
        state = {"adx": None, "ts": None, "error": type(exc).__name__}
    value, limit = state["adx"], float(settings.min_adx)
    if value is None:
        reason = "Poistka proti píle: chýbajú sviečky pre ADX – pre istotu nekupujem"
    elif value < limit:
        reason = f"Poistka proti píle: trh ide do strany (ADX {value:.0f} < {limit:g}) – nekupujem"
    else:
        reason = ""
    return {"ok": value is not None and value >= limit, "adx": value, "reason": reason, "enabled": True}


class AdxSeries:
    """ADX of one pair over history (fast what-if in the optimizer)."""

    def __init__(self, rows_oldest_first: list[list], timeframe: str, length: int):
        bar_ms = TF_MS[str(timeframe).lower()]
        self.close_times = [int(r[0]) + bar_ms for r in rows_oldest_first]
        self.values = adx([float(r[2]) for r in rows_oldest_first], [float(r[3]) for r in rows_oldest_first],
                          [float(r[4]) for r in rows_oldest_first], int(length))

    def at(self, ts_ms: int) -> float | None:
        """ADX of the last candle that had closed by ``ts_ms``."""
        i = bisect.bisect_right(self.close_times, int(ts_ms)) - 1
        return self.values[i] if i >= 0 else None
