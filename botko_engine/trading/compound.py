"""Compound interest (zložené úročenie) for the automatic DEMO trader.

The owner picks a start amount and a number of parallel trades. From then on the
amount per trade is (start + realized P&L of the bot's AUTO trades closed since
the start) / parallel trades: profits are reinvested, losses shrink the next
orders. The risk limits stay in force: the amount is capped by MAX OBJEDNÁVKA and
the order service still checks exposure and capital. Nothing here sends orders.
"""
from __future__ import annotations

import json
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Iterable

from botko_engine.accounting.fifo import calculate_fifo_realized_pnl

SETTING_KEY = "compound_state"
ZERO = Decimal("0")
MIN_ORDER_USDC = Decimal("5")
MAX_PARALLEL = 10


def load(store) -> dict[str, Any]:
    try:
        state = json.loads(store.get_engine_settings().get(SETTING_KEY) or "{}")
    except (ValueError, TypeError):
        state = {}
    return state if isinstance(state, dict) else {}


def validate(start_usdc: Any, parallel: Any) -> tuple[Decimal, int]:
    try:
        start = Decimal(str(start_usdc).strip().replace(",", "."))
        count = int(parallel)
    except Exception:
        raise ValueError("Suma a počet obchodov musia byť čísla.") from None
    if not start.is_finite() or not Decimal("10") <= start <= Decimal("10000000"):
        raise ValueError("Začiatočná suma musí byť 10 až 10 000 000 USDC.")
    if not 1 <= count <= MAX_PARALLEL:
        raise ValueError(f"Paralelné obchody pri úročení: 1 až {MAX_PARALLEL}.")
    if start / count < MIN_ORDER_USDC:
        raise ValueError(f"Na jeden obchod musí vyjsť aspoň {MIN_ORDER_USDC} USDC.")
    return start.quantize(Decimal("0.01")), count


def save(store, *, enabled: bool, start_usdc: Any, parallel: Any, now_ms: int, reset: bool = False) -> dict:
    start, count = validate(start_usdc, parallel)
    old = load(store)
    started = int(old.get("started_at_ms") or 0)
    if reset or not started or (enabled and not old.get("enabled")):
        started = now_ms          # (re)starting: only trades closed from now on count
    state = {"enabled": bool(enabled), "start_usdc": format(start, "f"), "parallel": count,
             "started_at_ms": started, "updated_at_ms": now_ms}
    store.save_engine_settings({SETTING_KEY: json.dumps(state)}, now_ms)
    return state


def realized_since(fills: Iterable[dict], since_ms: int) -> dict[str, Any]:
    """Realized P&L of AUTO (BKS) sell orders filled at or after ``since_ms``."""
    rows = list(fills)
    realized = calculate_fifo_realized_pnl(rows) if rows else {}
    by_key = {f"{str(r.get('instrument') or '').upper()}:{r.get('trade_id')}": r for r in rows}
    orders: dict[str, Decimal] = {}
    for key, item in realized.items():
        value = str(item.get("realized_pnl_usdc") or "")
        row = by_key.get(key) or {}
        if not value or int(row.get("timestamp_ms") or 0) < since_ms:
            continue
        if not str(row.get("client_order_id") or "").upper().startswith("BKS"):
            continue
        order = f"{row.get('instrument')}:{row.get('order_id') or key}"
        orders[order] = orders.get(order, ZERO) + Decimal(value)
    total = sum(orders.values(), ZERO)
    return {"realized_usdc": total, "trades": len(orders), "wins": sum(1 for v in orders.values() if v > 0)}


def status(state: dict, fills: Iterable[dict], limits: dict) -> dict[str, Any]:
    """Pool, amount per trade and warnings about risk limits that hold it back."""
    if not state.get("start_usdc"):
        return {"configured": False, "enabled": False}
    start = Decimal(str(state["start_usdc"]))
    parallel = int(state.get("parallel") or 1)
    since = int(state.get("started_at_ms") or 0)
    got = realized_since(fills, since)
    pool = start + got["realized_usdc"]
    per_trade = (pool / parallel).quantize(Decimal("0.01"), ROUND_DOWN) if pool > 0 else ZERO
    amount = per_trade
    warnings: list[str] = []
    capped_by = ""

    def limit(key: str) -> Decimal | None:
        try:
            value = Decimal(str(limits.get(key)))
            return value if value.is_finite() and value > 0 else None
        except Exception:
            return None
    max_order, max_exposure, capital = limit("max_order_usdc"), limit("max_exposure_usdc"), limit("capital_usdc")
    max_positions = int(limits.get("max_open_positions") or 0) if str(limits.get("max_open_positions") or "").isdigit() else 0
    if max_order is not None and amount > max_order:
        amount, capped_by = max_order, "MAX OBJEDNÁVKA"
        warnings.append(f"Limit MAX OBJEDNÁVKA {max_order} USDC brzdí úročenie – bot kupuje iba za {max_order} USDC "
                        f"namiesto {per_trade} USDC.")
    if max_exposure is not None and pool > max_exposure:
        warnings.append(f"Limit MAX EXPOZÍCIA {max_exposure} USDC je menší ako suma úročenia {pool.quantize(Decimal('0.01'))} USDC – "
                        "posledné obchody sa nezmestia.")
    if capital is not None and pool > capital:
        warnings.append(f"KAPITÁL BOTKA {capital} USDC je menší ako suma úročenia.")
    if max_positions and max_positions < parallel:
        warnings.append(f"Limit MAX POČET POZÍCIÍ ({max_positions}) je menší ako {parallel} paralelných obchodov.")
    blocked = ""
    if amount < MIN_ORDER_USDC:
        blocked = f"Suma úročenia klesla pod {MIN_ORDER_USDC} USDC na obchod – nové nákupy stoja."
    hundred = Decimal("100")
    suggested_capital = (pool * Decimal("1.5") / hundred).quantize(Decimal("1"), ROUND_UP) * hundred if pool > 0 else ZERO
    suggested_order = (per_trade * Decimal("1.5") / 10).quantize(Decimal("1"), ROUND_UP) * 10 if per_trade > 0 else ZERO
    return {
        "configured": True, "enabled": bool(state.get("enabled")), "start_usdc": format(start, "f"),
        "parallel": parallel, "started_at_ms": since,
        "realized_usdc": format(got["realized_usdc"].quantize(Decimal("0.01")), "f"),
        "pool_usdc": format(pool.quantize(Decimal("0.01")), "f"),
        "growth_pct": format((got["realized_usdc"] / start * 100).quantize(Decimal("0.01")), "f"),
        "per_trade_usdc": format(per_trade, "f"), "order_usdc": format(amount, "f"),
        "capped_by": capped_by, "trades": got["trades"], "wins": got["wins"],
        "warnings": warnings, "blocked_reason": blocked,
        # Limits with headroom for growth (+50 %): the owner may load them into the form and save.
        "suggested_limits": {"capital_usdc": format(suggested_capital, "f"),
                             "max_exposure_usdc": format(suggested_capital, "f"),
                             "max_position_usdc": format(suggested_order, "f"),
                             "max_order_usdc": format(suggested_order, "f"),
                             "max_open_positions": str(max(parallel, max_positions or 0))},
    }
