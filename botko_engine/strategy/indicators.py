"""TradingView-compatible indicator series used by the Botko strategies.

Every function takes plain lists (oldest first) and returns a list of the same
length with ``None`` where TradingView would return ``na``. Ports follow the
Pine reference implementations of ta.wma, ta.hma, ta.rma, ta.atr, ta.sar and
the T3 (Tillson) moving average used in the owner's scripts.
"""
from __future__ import annotations

import math


def wma(values: list[float | None], length: int) -> list[float | None]:
    """ta.wma: linearly weighted, newest value has the largest weight."""
    length = int(length)
    weight_sum = length * (length + 1) / 2
    n = len(values)
    out: list[float | None] = [None] * n
    # Sliding sums (O(n)); recomputed exactly after every None and every 64 steps
    # so rounding never drifts away from the textbook definition.
    total = weighted = 0.0
    run = 0            # consecutive non-None values ending at i
    exact_at = -1
    for i in range(n):
        v = values[i]
        if v is None:
            run = 0
            continue
        run += 1
        if run < length:
            continue
        if run == length or i - exact_at >= 64:
            window = values[i - length + 1:i + 1]
            total = sum(window)
            weighted = sum(x * (k + 1) for k, x in enumerate(window))
            exact_at = i
        else:
            weighted += length * v - total
            total += v - values[i - length]
        out[i] = weighted / weight_sum
    return out


def hma(values: list[float], length: int) -> list[float | None]:
    """ta.hma = wma(2 * wma(src, len/2) - wma(src, len), round(sqrt(len)))."""
    length = int(length)
    if length < 2:
        raise ValueError("HMA dĺžka musí byť aspoň 2.")
    half = wma(values, length // 2)
    full = wma(values, length)
    raw = [None if a is None or b is None else 2 * a - b for a, b in zip(half, full)]
    return wma(raw, max(1, math.floor(math.sqrt(length) + 0.5)))


def ema(values: list[float], length: int) -> list[float]:
    """ta.ema seeded with the first value (alpha = 2 / (len + 1))."""
    alpha = 2.0 / (int(length) + 1)
    out: list[float] = []
    for i, value in enumerate(values):
        out.append(value if i == 0 else alpha * value + (1 - alpha) * out[-1])
    return out


def t3(values: list[float], length: int, alpha: float) -> list[float]:
    """Tillson T3 exactly as in the owner's SAR script: gd(gd(gd(src)))."""
    def gd(src: list[float]) -> list[float]:
        e1 = ema(src, length)
        e2 = ema(e1, length)
        return [a * (1.0 + alpha) - b * alpha for a, b in zip(e1, e2)]
    return gd(gd(gd(values)))


def rma(values: list[float | None], length: int) -> list[float | None]:
    """ta.rma: Wilder's average, seeded with the SMA of the first ``length`` values."""
    length = int(length)
    out: list[float | None] = []
    acc: float | None = None
    window: list[float] = []
    for value in values:
        if value is None:
            out.append(acc)
            continue
        if acc is None:
            window.append(value)
            if len(window) == length:
                acc = sum(window) / length
            out.append(acc)
        else:
            acc = (acc * (length - 1) + value) / length
            out.append(acc)
    return out


def atr(highs: list[float], lows: list[float], closes: list[float], length: int) -> list[float | None]:
    """ta.atr: rma of the true range (first bar: high - low)."""
    tr = []
    for i in range(len(closes)):
        if i == 0:
            tr.append(highs[i] - lows[i])
        else:
            prev = closes[i - 1]
            tr.append(max(highs[i] - lows[i], abs(highs[i] - prev), abs(lows[i] - prev)))
    return rma(tr, length)


def psar(highs: list[float], lows: list[float], closes: list[float],
         start: float, inc: float, maximum: float) -> list[float | None]:
    """ta.sar (Pine reference implementation, bar by bar).

    The value depends on where the series starts only until the first trend
    reversal; after that it is identical to TradingView's.
    """
    out: list[float | None] = []
    result = max_min = acceleration = None
    is_below = False
    for i in range(len(closes)):
        if i == 0:
            out.append(None)
            continue
        first_trend_bar = False
        if i == 1:
            if closes[1] > closes[0]:
                is_below, max_min, result = True, highs[1], lows[0]
            else:
                is_below, max_min, result = False, lows[1], highs[0]
            first_trend_bar = True
            acceleration = start
        result = result + acceleration * (max_min - result)
        if is_below:
            if result > lows[i]:
                first_trend_bar, is_below = True, False
                result = max(highs[i], max_min)
                max_min, acceleration = lows[i], start
        else:
            if result < highs[i]:
                first_trend_bar, is_below = True, True
                result = min(lows[i], max_min)
                max_min, acceleration = highs[i], start
        if not first_trend_bar:
            if is_below:
                if highs[i] > max_min:
                    max_min = highs[i]
                    acceleration = min(acceleration + inc, maximum)
            else:
                if lows[i] < max_min:
                    max_min = lows[i]
                    acceleration = min(acceleration + inc, maximum)
        if is_below:
            result = min(result, lows[i - 1])
            if i > 1:
                result = min(result, lows[i - 2])
        else:
            result = max(result, highs[i - 1])
            if i > 1:
                result = max(result, highs[i - 2])
        out.append(result)
    return out


def heikin_ashi(candles: list[dict]) -> list[dict]:
    """HA candles from dicts with ts/open/high/low/close/volume."""
    out: list[dict] = []
    for c in candles:
        ha_close = (c["open"] + c["high"] + c["low"] + c["close"]) / 4.0
        ha_open = (c["open"] + c["close"]) / 2.0 if not out else (out[-1]["open"] + out[-1]["close"]) / 2.0
        out.append({"ts": c["ts"], "open": ha_open, "close": ha_close,
                    "high": max(c["high"], ha_open, ha_close), "low": min(c["low"], ha_open, ha_close),
                    "volume": c.get("volume", 0.0)})
    return out


SOURCES = ("close", "hl2", "hlc3", "ohlc4")


def source(candles: list[dict], name: str) -> list[float]:
    name = str(name).lower()
    if name == "hl2":
        return [(c["high"] + c["low"]) / 2 for c in candles]
    if name == "hlc3":
        return [(c["high"] + c["low"] + c["close"]) / 3 for c in candles]
    if name == "ohlc4":
        return [(c["open"] + c["high"] + c["low"] + c["close"]) / 4 for c in candles]
    return [c["close"] for c in candles]


def parse_okx_candles(rows: list) -> list[dict]:
    """OKX candle rows -> dicts sorted oldest first (confirm kept as "0"/"1")."""
    out = []
    for row in rows or []:
        try:
            out.append({"ts": int(row[0]), "open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
                        "close": float(row[4]), "volume": float(row[5]),
                        "confirm": str(row[8]) if len(row) > 8 else "1"})
        except (TypeError, ValueError, IndexError):
            continue
    return sorted(out, key=lambda c: c["ts"])


def adx(highs: list[float], lows: list[float], closes: list[float], length: int) -> list[float | None]:
    """ta.adx (Wilder's DMI): trend strength 0-100, None while warming up.

    Under ~20 the market moves sideways (no trend), above ~25 it trends.
    """
    n = len(closes)
    plus_dm: list[float | None] = [None] * n
    minus_dm: list[float | None] = [None] * n
    tr: list[float | None] = [None] * n
    for i in range(1, n):
        up, down = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0
        prev = closes[i - 1]
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - prev), abs(lows[i] - prev))
    s_tr, s_plus, s_minus = rma(tr, length), rma(plus_dm, length), rma(minus_dm, length)
    dx: list[float | None] = []
    for t, p, m in zip(s_tr, s_plus, s_minus):
        if t is None or p is None or m is None or t <= 0:
            dx.append(None)
            continue
        di_plus, di_minus = 100 * p / t, 100 * m / t
        total = di_plus + di_minus
        dx.append(100 * abs(di_plus - di_minus) / total if total > 0 else 0.0)
    return rma(dx, length)
