"""Account simulation: what the backtest trades would have done to a real balance.

The backtest scores every trade in % of one order. The owner wants money: start balance,
amount per trade, how many trades may run at once and the daily loss limit decide which
trades the bot really takes. Read-only maths, never orders.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/Bratislava"


def _day(ms: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d")


def simulate(trades: Iterable[dict], *, balance: float, order_usdc: float, max_parallel: int,
             daily_loss_pct: float = 0.0, max_exposure_usdc: float = 0.0,
             tz_name: str = DEFAULT_TZ, compound: bool = False) -> dict[str, Any]:
    """``trades``: dicts with instrument, opened_ms, closed_ms and pct (net after fees).

    Rules like the live bot: one position per pair, at most ``max_parallel`` open,
    never more invested than free money (and ``max_exposure_usdc`` when > 0), and after
    the realized loss of the day reaches ``daily_loss_pct`` % of the day-start balance
    no new buys until midnight (Europe/Bratislava). A trade still open at the end of
    the period is valued at the last price.

    ``compound``: like the live "Zložené úročenie" – every new trade gets
    (start balance + closed P&L so far) / ``max_parallel`` instead of ``order_usdc``.
    """
    if balance <= 0 or order_usdc <= 0 or max_parallel < 1:
        raise ValueError("Zostatok, suma na obchod a počet paralelných obchodov musia byť kladné.")
    tz = ZoneInfo(tz_name)
    items = sorted((t for t in trades if t.get("opened_ms") is not None),
                   key=lambda t: (int(t["opened_ms"]), str(t.get("instrument") or "")))
    cash = float(balance)            # money not tied in open trades (realized)
    realized = float(balance)        # balance counting only closed trades
    peak = realized
    max_dd = 0.0
    open_: list[dict] = []
    day_start: dict[str, float] = {}
    day_pnl: dict[str, float] = {}
    taken = wins = 0
    last_order = float(order_usdc)
    skipped = {"parallel": 0, "daily_limit": 0, "money": 0, "same_pair": 0}

    def close_until(ms: int | None):
        nonlocal cash, realized, peak, max_dd
        open_.sort(key=lambda o: o["closed_ms"])
        while open_ and (ms is None or open_[0]["closed_ms"] <= ms):
            o = open_.pop(0)
            cash += o["amount"] + o["pnl"]
            realized += o["pnl"]
            d = _day(o["closed_ms"], tz)
            day_start.setdefault(d, realized - o["pnl"])
            day_pnl[d] = day_pnl.get(d, 0.0) + o["pnl"]
            peak = max(peak, realized)
            max_dd = max(max_dd, peak - realized)

    for t in items:
        opened = int(t["opened_ms"])
        close_until(opened)
        d = _day(opened, tz)
        day_start.setdefault(d, realized)
        if any(o["instrument"] == t.get("instrument") for o in open_):
            skipped["same_pair"] += 1
            continue
        if daily_loss_pct > 0 and -day_pnl.get(d, 0.0) >= day_start[d] * daily_loss_pct / 100:
            skipped["daily_limit"] += 1
            continue
        if len(open_) >= max_parallel:
            skipped["parallel"] += 1
            continue
        invested = sum(o["amount"] for o in open_)
        amount = max(0.0, realized) / max_parallel if compound else float(order_usdc)
        if amount < 1 or amount > cash + 1e-9 or (max_exposure_usdc > 0 and invested + amount > max_exposure_usdc + 1e-9):
            skipped["money"] += 1
            continue
        last_order = amount
        pnl = amount * float(t["pct"]) / 100
        cash -= amount
        open_.append({"instrument": t.get("instrument"), "amount": amount, "pnl": pnl,
                      "closed_ms": int(t.get("closed_ms") or opened)})
        taken += 1
        wins += pnl > 0
    close_until(None)
    days = [{"day": d, "pnl_usdc": round(v, 2)} for d, v in sorted(day_pnl.items())]
    pnl_total = realized - balance
    return {
        "start_usdc": round(balance, 2), "final_usdc": round(realized, 2),
        "pnl_usdc": round(pnl_total, 2), "pnl_pct": round(pnl_total / balance * 100, 2),
        "trades_total": len(items), "taken": taken, "wins": wins,
        "win_rate_pct": round(wins / taken * 100, 1) if taken else None,
        "skipped": skipped, "skipped_total": sum(skipped.values()),
        "max_drawdown_usdc": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd / peak * 100, 2) if peak > 0 else 0.0,
        "best_day": max(days, key=lambda x: x["pnl_usdc"]) if days else None,
        "worst_day": min(days, key=lambda x: x["pnl_usdc"]) if days else None,
        "days": days,
        "settings": {"balance": balance, "order_usdc": order_usdc, "max_parallel": max_parallel,
                     "daily_loss_pct": daily_loss_pct, "max_exposure_usdc": max_exposure_usdc,
                     "compound": bool(compound)},
        "last_order_usdc": round(last_order, 2),
    }
