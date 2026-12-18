"""Owner's trading day (Europe/Bratislava): realized P&L, daily loss limit, summary."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from botko_engine.accounting.fifo import calculate_fifo_realized_pnl

TZ = ZoneInfo("Europe/Bratislava")
ZERO = Decimal("0")


def local_day(now_s: float) -> str:
    return datetime.fromtimestamp(now_s, TZ).strftime("%Y-%m-%d")


def day_bounds_ms(now_s: float) -> tuple[int, int]:
    local = datetime.fromtimestamp(now_s, TZ)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=1, hours=2)).replace(hour=0)   # DST-safe next midnight
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def day_stats(fills: Iterable[dict], now_s: float) -> dict[str, Any]:
    """Realized results of the bot's fills closed today (local day), per SELL order."""
    rows = list(fills)
    start, end = day_bounds_ms(now_s)
    realized = calculate_fifo_realized_pnl(rows) if rows else {}
    by_key = {f"{str(r.get('instrument') or '').upper()}:{r.get('trade_id')}": r for r in rows}
    orders: dict[str, dict] = {}
    buys = set()
    for row in rows:
        ts = int(row.get("timestamp_ms") or 0)
        if start <= ts < end and str(row.get("side") or "").lower() == "buy":
            buys.add(f"{row.get('instrument')}:{row.get('order_id')}")
    for key, item in realized.items():
        value = str(item.get("realized_pnl_usdc") or "")
        row = by_key.get(key) or {}
        ts = int(row.get("timestamp_ms") or 0)
        if not value or not (start <= ts < end):
            continue
        order = f"{row.get('instrument')}:{row.get('order_id') or key}"
        entry = orders.setdefault(order, {"instrument": str(row.get("instrument") or ""), "pnl": ZERO})
        entry["pnl"] += Decimal(value)
    pnls = [o["pnl"] for o in orders.values()]
    total = sum(pnls, ZERO)
    best = max(orders.values(), key=lambda o: o["pnl"]) if orders else None
    worst = min(orders.values(), key=lambda o: o["pnl"]) if orders else None
    return {
        "day": local_day(now_s), "realized_usdc": total, "closed_trades": len(pnls),
        "wins": sum(1 for p in pnls if p > 0), "buys": len(buys),
        "best": best, "worst": worst,
    }


def daily_loss_limit(settings: dict) -> Decimal:
    """USDC loss that stops new BUYs today (0 = off): capital x max_daily_loss_pct."""
    try:
        pct = Decimal(str(settings.get("max_daily_loss_pct", "3")))
        capital = Decimal(str(settings.get("capital_usdc", "0")))
    except Exception:
        return ZERO
    if not pct.is_finite() or not capital.is_finite() or pct <= 0 or capital <= 0:
        return ZERO
    return (capital * pct / 100).quantize(Decimal("0.01"))


def summary_text(stats: dict, *, open_positions: int, auto_on: bool, strategy: str, limit_usdc: Decimal,
                 blocked: bool) -> str:
    q = Decimal("0.01")
    total = stats["realized_usdc"].quantize(q)
    sign = "+" if total >= 0 else ""
    n = stats["closed_trades"]
    lines = [f"📊 Denný súhrn Botko · {stats['day']} (DEMO)",
             f"Zisk/strata dnes: {sign}{total} USDC",
             f"Uzavreté obchody: {n}" + (f" · ziskové {stats['wins']} ({round(stats['wins'] / n * 100)} %)" if n else ""),
             f"Nákupy dnes: {stats['buys']} · otvorené pozície: {open_positions}"]
    if stats.get("best") and n:
        b, w = stats["best"], stats["worst"]
        lines.append(f"Najlepší: {b['instrument']} {'+' if b['pnl'] >= 0 else ''}{b['pnl'].quantize(q)} USDC")
        lines.append(f"Najhorší: {w['instrument']} {'+' if w['pnl'] >= 0 else ''}{w['pnl'].quantize(q)} USDC")
    lines.append(f"Stratégia: {strategy} · auto {'ZAPNUTÉ' if auto_on else 'VYPNUTÉ'}")
    if limit_usdc > 0:
        lines.append(f"Denný limit straty: {limit_usdc} USDC" + (" – DOSIAHNUTÝ, nákupy stoja do polnoci" if blocked else ""))
    return "\n".join(lines)
