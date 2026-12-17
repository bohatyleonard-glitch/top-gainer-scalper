"""Deterministic, restart-safe FIFO cost basis from persisted OKX execution fills."""
from collections import defaultdict, deque
from decimal import Decimal, InvalidOperation


ZERO = Decimal("0")


def _d(value, field: str) -> Decimal:
    try:
        result = Decimal(str(value if value not in (None, "") else "0"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field} in persisted fill") from exc
    if not result.is_finite():
        raise ValueError(f"Non-finite {field} in persisted fill")
    return result


def calculate_fifo_realized_pnl(rows: list[dict]) -> dict[str, dict[str, str]]:
    """Return FIFO result by trade_id; unknown costs/fees are explicitly incomplete.

    Only persisted OKX DEMO USDC spot fills are accepted. Deposits/transfers are not
    assigned an invented acquisition cost: a sell beyond known FIFO lots is marked
    INVENTORY_SHORTFALL. Fees in base currency are already reflected in net_base_qty;
    quote-currency fees/rebates adjust USDC cost/proceeds. Third-asset fees make the
    affected calculation unknown because no historical conversion is available.
    """
    ordered = sorted(rows, key=lambda r: (
        int(r.get("timestamp_ms") or 0), str(r.get("trade_id") or "")
    ))
    lots: dict[str, deque] = defaultdict(deque)
    results: dict[str, dict[str, str]] = {}

    for row in ordered:
        trade_id = str(row.get("trade_id") or "")
        if not trade_id:
            raise ValueError("Persisted fill is missing trade_id")
        instrument = str(row.get("instrument") or "").upper()
        parts = instrument.split("-", 1)
        if len(parts) != 2 or parts[1] != "USDC":
            raise ValueError(f"FIFO supports only USDC spot instruments: {instrument}")
        base, quote = parts
        side = str(row.get("side") or "").lower()
        qty = _d(row.get("quantity"), "quantity")
        price = _d(row.get("price"), "price")
        fee = _d(row.get("fee"), "fee")
        rebate = _d(row.get("rebate"), "rebate")
        fee_ccy = str(row.get("fee_currency") or "").upper()
        rebate_ccy = str(row.get("rebate_currency") or "").upper()
        net_qty_value = row.get("net_base_qty")
        net_qty = _d(net_qty_value if net_qty_value not in (None, "") else qty, "net_base_qty")
        if qty <= ZERO or price <= ZERO or net_qty < ZERO or rebate < ZERO:
            raise ValueError(f"Invalid quantity/price/fee data for {trade_id}")
        gross = qty * price
        third_fee = (fee != ZERO and fee_ccy not in {base, quote}) or (
            rebate != ZERO and rebate_ccy not in {base, quote}
        )

        if side == "buy":
            # OKX fee is signed (charge negative); quote rebate is positive.
            cost = gross - (fee if fee_ccy == quote else ZERO) - (
                rebate if rebate_ccy == quote else ZERO
            )
            known = not third_fee
            if cost < ZERO:
                raise ValueError(f"Negative FIFO acquisition cost for {trade_id}")
            lots[instrument].append({
                "remaining": net_qty,
                "cost": cost if known else None,
            })
            result_key = f"{instrument}:{trade_id}"
            results[result_key] = {
                "cost_basis_usdc": format(cost, "f") if known else "",
                "realized_pnl_usdc": "",
                "status": "ACQUISITION_RECORDED" if known else "INCOMPLETE_THIRD_ASSET_FEE",
                "requested_base_qty": format(net_qty, "f"),
                "matched_base_qty": "0",
                "shortfall_base_qty": "0",
                "cost_basis_known": "true" if known else "false",
                "matched_cost_basis_known": "true" if known else "false",
                "full_cost_basis_known": "true" if known else "false",
                "account_mode": str(row.get("account_mode") or "DEMO").upper(),
            }
            continue

        if side != "sell":
            raise ValueError(f"Invalid fill side for {trade_id}")

        remaining = net_qty
        matched_cost = ZERO
        matched_qty = ZERO
        cost_known = True
        queue = lots[instrument]
        while remaining > ZERO and queue:
            lot = queue[0]
            available = lot["remaining"]
            take = min(remaining, available)
            if lot["cost"] is None:
                cost_known = False
            elif available > ZERO:
                matched_cost += lot["cost"] * (take / available)
            lot["remaining"] -= take
            if lot["cost"] is not None:
                lot["cost"] -= lot["cost"] * (take / available)
            remaining -= take
            matched_qty += take
            if lot["remaining"] == ZERO:
                queue.popleft()

        proceeds = gross + (fee if fee_ccy == quote else ZERO) + (
            rebate if rebate_ccy == quote else ZERO
        )
        if proceeds < ZERO:
            raise ValueError(f"Negative FIFO sale proceeds for {trade_id}")
        status = "CONFIRMED"
        pnl = ""
        basis = format(matched_cost, "f") if cost_known else ""
        if third_fee or not cost_known:
            status = "INCOMPLETE_THIRD_ASSET_FEE"
        elif remaining > ZERO:
            status = "INVENTORY_SHORTFALL"
        else:
            pnl = format(proceeds - matched_cost, "f")
        result_key = f"{instrument}:{trade_id}"
        results[result_key] = {
            "cost_basis_usdc": basis,
            "realized_pnl_usdc": pnl,
            "status": status,
            "requested_base_qty": format(net_qty, "f"),
            "matched_base_qty": format(matched_qty, "f"),
            "shortfall_base_qty": format(remaining, "f"),
            # A matched portion can have a known cost even when the sale is
            # larger than the available FIFO inventory. Keep that distinct from
            # a fully covered sale so downstream tax reports cannot overstate it.
            "cost_basis_known": "true" if cost_known and not third_fee and remaining == ZERO else "false",
            "matched_cost_basis_known": "true" if cost_known and not third_fee else "false",
            "full_cost_basis_known": "true" if cost_known and not third_fee and remaining == ZERO else "false",
            "account_mode": str(row.get("account_mode") or "DEMO").upper(),
        }

    return results
