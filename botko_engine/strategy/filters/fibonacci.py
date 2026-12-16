"""Reusable Fibonacci pivot-level buy filter.

This module only calculates levels and evaluates a caller-supplied confirmed
candle close. It never creates a trade signal or submits an order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FIB_LEVELS = {
    "0.50": 0.50,
    "0.618": 0.618,
    "0.786": 0.786,
    "1.272": 1.272,
}


def _num(value: Any) -> float | None:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class FibonacciFilterResult:
    available: bool
    selected_level: str
    level_price: float | None
    signal_price: float
    allowed: bool
    reason: str



def compute_heikin_ashi_ohlc(candles: list) -> list:
    """Return OHLC rows transformed to TradingView-style Heikin-Ashi candles.

    Pivot detection on a Heikin-Ashi chart uses HA highs/lows, not the raw
    exchange highs/lows. Keep all other OKX candle fields unchanged.
    """
    out: list[list] = []
    prev_ha_open = prev_ha_close = None
    for candle in candles:
        row = list(candle)
        o, h, low, close = (_num(candle[i]) for i in (1, 2, 3, 4))
        if any(value is None for value in (o, h, low, close)):
            return []
        ha_close = (o + h + low + close) / 4.0
        ha_open = (o + close) / 2.0 if prev_ha_open is None else (prev_ha_open + prev_ha_close) / 2.0
        row[1] = ha_open
        row[2] = max(h, ha_open, ha_close)
        row[3] = min(low, ha_open, ha_close)
        row[4] = ha_close
        out.append(row)
        prev_ha_open, prev_ha_close = ha_open, ha_close
    return out


def compute_fibonacci_levels(candles: list, pivot_len: int = 2) -> dict[str, float] | None:
    """Mirror the supplied Pine logic: latest confirmed pivot high/low, then Fib levels."""
    length = int(pivot_len)
    if not 1 <= length <= 10:
        raise ValueError("Fibonacci pivot length musí byť v rozsahu 1 až 10.")
    if len(candles) < (2 * length + 1):
        return None

    last_high: float | None = None
    last_low: float | None = None
    # A pivot is only known after the requested number of candles to its right.
    for current in range(2 * length, len(candles) + 1):
        pivot_index = current - length - 1
        left = pivot_index - length
        right = pivot_index + length
        if left < 0 or right >= current:
            continue
        highs = [_num(c[2]) for c in candles[left:right + 1]]
        lows = [_num(c[3]) for c in candles[left:right + 1]]
        candidate_high = _num(candles[pivot_index][2])
        candidate_low = _num(candles[pivot_index][3])
        if candidate_high is None or candidate_low is None or any(v is None for v in highs + lows):
            continue
        # Tie handling: accept the candidate only if it is the rightmost
        # occurrence of the extreme in the pivot window.
        if candidate_high == max(highs) and candidate_high > max(highs[length + 1:]):
            last_high = candidate_high
        if candidate_low == min(lows) and candidate_low < min(lows[length + 1:]):
            last_low = candidate_low

    if last_high is None or last_low is None:
        return None
    # Match the Pine formulas literally. Do not reject a negative or zero
    # range: Pine evaluates the same arithmetic when the latest pivot order
    # is reversed or both pivot prices are equal.
    span = last_high - last_low
    return {
        "0.50": last_high - span * 0.50,
        "0.618": last_high - span * 0.618,
        "0.786": last_high - span * 0.786,
        "1.272": last_high + span * 0.272,
    }


class FibonacciBuyFilter:
    """Reusable optional filter: a BUY candidate passes only above its chosen Fib line."""

    def evaluate(
        self,
        candles: list,
        signal_price: float,
        *,
        pivot_len: int = 2,
        selected_level: str = "0.786",
    ) -> FibonacciFilterResult:
        key = str(selected_level)
        if key not in FIB_LEVELS:
            raise ValueError("Nepodporovaná Fibonacci hladina.")
        levels = compute_fibonacci_levels(candles, pivot_len)
        price = float(signal_price)
        if levels is None or key not in levels:
            return FibonacciFilterResult(
                False, key, None, price, False,
                "Fibonacci hladina zatiaľ nie je dostupná z potvrdených pivotov.",
            )
        fib_price = levels[key]
        allowed = price > fib_price
        return FibonacciFilterResult(
            True, key, fib_price, price, allowed,
            "Cena uzavretej sviečky je nad zvolenou Fibonacci hladinou."
            if allowed else
            "Cena uzavretej sviečky nie je nad zvolenou Fibonacci hladinou.",
        )
