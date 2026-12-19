"""45-minute candles built from OKX 15-minute candles.

OKX has no 45m bar. Three 15m candles make one 45m candle, aligned to the UTC day
(24 h = 32 × 45 min), exactly like TradingView's 45m chart. One 45m candle is
confirmed only when all three of its 15m candles are confirmed.
"""
from __future__ import annotations

from typing import Callable

BAR_45M = "45m"
MS_15M = 900_000
MS_45M = 2_700_000


def is_45m(bar: str) -> bool:
    return str(bar or "").strip().lower() == BAR_45M


def aggregate_45m(rows: list) -> list[list]:
    """OKX 15m rows (any order) -> OKX-style 45m rows, newest first.

    The oldest group is dropped when the download started in its middle; the
    newest group may be incomplete and is then marked as forming (confirm "0").
    """
    parsed = []
    for row in rows or []:
        try:
            parsed.append((int(row[0]), [str(v) for v in row]))
        except (TypeError, ValueError, IndexError):
            continue
    parsed.sort(key=lambda item: item[0])
    groups: dict[int, list[list[str]]] = {}
    for ts, row in parsed:
        groups.setdefault(ts - ts % MS_45M, []).append(row)
    keys = sorted(groups)
    out = []
    for n, start in enumerate(keys):
        part = groups[start]
        complete = len(part) == 3
        if n == 0 and not complete:
            continue   # started in the middle of the group: the open/high/low would be wrong
        def num(i: int, pick=sum) -> str:
            return format(pick(float(r[i]) for r in part), "f")
        confirmed = complete and all(len(r) <= 8 or str(r[8]) == "1" for r in part)
        out.append([str(start), part[0][1], num(2, max), num(3, min), part[-1][4], num(5),
                    num(6) if all(len(r) > 6 for r in part) else "0",
                    num(7) if all(len(r) > 7 for r in part) else "0",
                    "1" if confirmed else "0"])
    out.reverse()
    return out


def read_candles(get_candles: Callable[[str, str, int], dict], instrument: str, bar: str, limit: int) -> dict:
    """``get_candles`` for every OKX bar plus 45m (one request of 15m candles)."""
    if not is_45m(bar):
        return get_candles(instrument, bar, limit)
    response = get_candles(instrument, "15m", min(300, max(3, int(limit) * 3 + 3)))
    if not isinstance(response, dict) or response.get("code") not in (None, "0"):
        return response
    return {**response, "data": aggregate_45m(response.get("data") or [])[:int(limit)]}
