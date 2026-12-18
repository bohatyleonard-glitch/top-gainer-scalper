"""OKX LIVE SPOT top movers (24 h change). Read-only market data, never orders."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

QUOTES = ("USDC", "USDT")
STABLE_BASES = frozenset({"USDC", "USDT", "DAI", "EURC", "FDUSD", "TUSD", "USDG", "PYUSD", "USDE", "EUR", "USD1"})


def _dec(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def top_movers(rows: Iterable[dict], *, quote: str = "USDC", limit: int = 10,
               min_volume_quote: Decimal = Decimal("50000"),
               bot_pairs: Iterable[str] = ()) -> dict[str, list[dict]]:
    """Top gainers and losers by 24 h change among liquid ``*-quote`` SPOT pairs.

    24 h change = last / open24h - 1 (OKX rolling 24 h). Stablecoins and pairs with
    less than ``min_volume_quote`` of 24 h quote volume are skipped (thin books).
    """
    quote = str(quote).upper()
    bot = {str(p).upper() for p in bot_pairs}
    items = []
    for row in rows:
        inst = str(row.get("instId") or "").upper()
        base, _, q = inst.partition("-")
        if q != quote or not base or base in STABLE_BASES:
            continue
        last, open24, vol_quote = _dec(row.get("last")), _dec(row.get("open24h")), _dec(row.get("volCcy24h"))
        if last is None or open24 is None or last <= 0 or open24 <= 0:
            continue
        if vol_quote is None or vol_quote < min_volume_quote:
            continue
        change = (last / open24 - 1) * 100
        items.append({
            "instrument": inst, "last": format(last, "f"),
            "change_24h_pct": format(change.quantize(Decimal("0.01")), "f"),
            "high_24h": str(row.get("high24h") or ""), "low_24h": str(row.get("low24h") or ""),
            "volume_24h_quote": format(vol_quote.quantize(Decimal("1")), "f"),
            "in_bot": inst in bot, "_change": change,
        })
    gainers = sorted((i for i in items if i["_change"] > 0), key=lambda i: i["_change"], reverse=True)[:limit]
    losers = sorted((i for i in items if i["_change"] < 0), key=lambda i: i["_change"])[:limit]
    for item in items:
        item.pop("_change", None)
    return {"gainers": gainers, "losers": losers, "pairs_checked": len(items)}
