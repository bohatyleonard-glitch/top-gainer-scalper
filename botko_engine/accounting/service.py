"""Reconcile an OKX order with its execution fills; never invent missing accounting data."""
from decimal import Decimal, InvalidOperation
import time
import csv
import io
import os
import re
from pathlib import Path
from datetime import datetime, timezone

from botko_engine.core.models import ExecutionFill
from botko_engine.accounting.fifo import calculate_fifo_realized_pnl
from botko_engine.exchanges.okx_client import OKXError


def _decimal(value, field: str, *, allow_zero: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise OKXError(f"OKX accounting field {field} is missing or not numeric")
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
        raise OKXError(f"OKX accounting field {field} has an invalid value")
    return result


def normalize_okx_fill(row: dict, *, instrument: str, order_id: str, side: str) -> ExecutionFill:
    """Convert one raw OKX fill. OKX fee is signed: charges are normally negative."""
    base, quote = instrument.split("-", 1)
    if quote != "USDC":
        raise OKXError("Accounting accepts only USDC-quoted SPOT instruments")
    if str(row.get("instId") or instrument).upper() != instrument:
        raise OKXError("Fill instrument does not match the requested order")
    if str(row.get("ordId") or "") != str(order_id):
        raise OKXError("Fill ordId does not match the requested order")
    trade_id = str(row.get("tradeId") or "")
    if not trade_id:
        raise OKXError("Fill is missing tradeId")
    row_side = str(row.get("side") or side).lower()
    if row_side != side:
        raise OKXError("Fill side does not match the order side")
    qty = _decimal(row.get("fillSz"), "fillSz", allow_zero=False)
    price = _decimal(row.get("fillPx"), "fillPx", allow_zero=False)
    try:
        fee = Decimal(str(row.get("fee", "0")))
    except (InvalidOperation, TypeError, ValueError):
        raise OKXError("OKX accounting field fee is not numeric")
    if not fee.is_finite():
        raise OKXError("OKX accounting field fee is not finite")
    fee_ccy = str(row.get("feeCcy") or "")
    if not fee_ccy:
        raise OKXError("Fill is missing feeCcy")
    try:
        # fillTime is the actual execution time; ts is record-generation time.
        ts = int(row.get("fillTime"))
    except (TypeError, ValueError):
        raise OKXError("Fill is missing a valid UTC timestamp")
    if ts <= 0:
        raise OKXError("Fill timestamp must be positive")

    # OKX fee is signed. For BUY, a negative base-currency fee reduces the
    # amount received. For SELL, it increases the amount of base asset consumed.
    try:
        rebate = Decimal(str(row.get("rebate", "0") or "0"))
    except (InvalidOperation, TypeError, ValueError):
        raise OKXError("OKX accounting field rebate is not numeric")
    if not rebate.is_finite() or rebate < 0:
        raise OKXError("OKX rebate must be a finite non-negative amount")
    rebate_ccy = str(row.get("rebateCcy") or "").upper()
    base_fee = fee if fee_ccy.upper() == base else Decimal("0")
    base_rebate = rebate if rebate_ccy == base else Decimal("0")
    if side == "buy":
        net_base = qty + base_fee + base_rebate
    else:
        net_base = qty - base_fee - base_rebate
    if net_base < 0:
        raise OKXError("Fee exceeds executed base quantity; accounting requires review")

    return ExecutionFill(
        exchange="OKX", account_mode="DEMO", instrument=instrument, order_id=str(order_id),
        client_order_id=str(row.get("clOrdId") or ""), trade_id=trade_id, side=side,
        quantity=qty, price=price, fee=fee, fee_currency=fee_ccy.upper(), timestamp_ms=ts,
        base_currency=base, quote_currency=quote, net_base_qty=net_base,
        rebate=rebate, rebate_currency=rebate_ccy,
    )


class AccountingService:
    def __init__(self, okx_client, store):
        self.okx = okx_client
        self.store = store

    def sync_order(self, instrument: str, order_id: str, *, raw_fills: list[dict] | None = None) -> dict:
        """Fetch order details + all fills, validate aggregates, persist idempotently."""
        instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
        if not order_id:
            raise ValueError("order_id is required")
        order_payload = self.okx.get_order(instrument, str(order_id))
        order_rows = order_payload.get("data")
        if not isinstance(order_rows, list) or len(order_rows) != 1:
            raise OKXError("OKX returned no unique order detail; accounting is incomplete")
        raw_order = order_rows[0]
        if str(raw_order.get("ordId") or "") != str(order_id):
            raise OKXError("OKX order detail ordId mismatch")
        if str(raw_order.get("instId") or "").upper() != instrument:
            raise OKXError("OKX order detail instrument mismatch")
        side = str(raw_order.get("side") or "").lower()
        if side not in {"buy", "sell"}:
            raise OKXError("OKX order detail has invalid side")
        client_id = str(raw_order.get("clOrdId") or "")
        fills = raw_fills if raw_fills is not None else self.okx.get_fills_for_order(instrument, str(order_id))
        normalized = [normalize_okx_fill(row, instrument=instrument, order_id=str(order_id), side=side) for row in fills]
        for fill in normalized:
            if client_id and fill.client_order_id and fill.client_order_id != client_id:
                raise OKXError("Fill clOrdId does not match the order clOrdId")
        if not normalized:
            # A live/partially filled order can legitimately have no fills yet.
            # Keep order status, but clearly mark that execution accounting is pending.
            acc_fill = _decimal(raw_order.get("accFillSz", "0"), "accFillSz")
            if acc_fill != 0:
                raise OKXError("Order reports executed quantity but OKX returned no fills")

        fill_total = sum((item.quantity for item in normalized), Decimal("0"))
        order_fill_total = _decimal(raw_order.get("accFillSz", "0"), "accFillSz")
        # A long-lived order may contain fills older than the discovery window.
        # In that case, fetch the complete order-scoped history once before failing.
        if raw_fills is not None and fill_total != order_fill_total:
            fills = self.okx.get_fills_for_order(instrument, str(order_id))
            normalized = [normalize_okx_fill(row, instrument=instrument, order_id=str(order_id), side=side) for row in fills]
            for fill in normalized:
                if client_id and fill.client_order_id and fill.client_order_id != client_id:
                    raise OKXError("Fill clOrdId does not match the order clOrdId")
            fill_total = sum((item.quantity for item in normalized), Decimal("0"))
        if fill_total != order_fill_total:
            raise OKXError(f"Fill sum ({fill_total}) does not match OKX accFillSz ({order_fill_total})")

        # Weighted average price check against the exchange order summary.
        if fill_total > 0:
            weighted_avg = sum((item.quantity * item.price for item in normalized), Decimal("0")) / fill_total
            order_avg = _decimal(raw_order.get("avgPx", "0"), "avgPx", allow_zero=True)
            if order_avg == 0 or abs(weighted_avg - order_avg) > max(Decimal("0.00000001"), order_avg * Decimal("0.000001")):
                raise OKXError("Fill weighted average price does not reconcile with OKX order avgPx")

        now_ms = int(time.time() * 1000)
        order_record = {
            "account_mode": "DEMO", "exchange": "OKX", "instrument": instrument,
            "order_id": str(order_id), "client_order_id": client_id, "side": side,
            "status": str(raw_order.get("state") or "unknown"),
            "created_at_ms": int(raw_order.get("cTime") or 0) or None,
            "updated_at_ms": int(raw_order.get("uTime") or 0) or None,
            "acc_fill_sz": order_fill_total, "avg_px": raw_order.get("avgPx") or "0",
            "fee": raw_order.get("fee") or "0", "fee_currency": raw_order.get("feeCcy") or "",
            "last_synced_at_ms": now_ms,
        }
        from dataclasses import replace
        normalized = [replace(fill, client_order_id=fill.client_order_id or client_id) for fill in normalized]
        # A matching fill aggregate is not enough while OKX still reports the
        # order as live/partially_filled. A zero-fill live order must remain
        # unresolved so another order cannot race the still-open order.
        terminal_states = {"filled", "canceled", "mmp_canceled"}
        order_state = order_record["status"].lower()
        fills_match = (fill_total == order_fill_total)
        complete = fills_match and order_state in terminal_states
        event_payload = {"instrument": instrument, "fills_seen": len(normalized),
                         "acc_fill_sz": str(order_fill_total),
                         "weighted_avg_px": str((sum((x.quantity * x.price for x in normalized), Decimal("0")) / fill_total) if fill_total else Decimal("0")),
                         "status": order_record["status"], "fills_match": fills_match,
                         "terminal_state": order_state in terminal_states}
        inserted = self.store.persist_reconciled_order(
            order_record, normalized,
            {"event_type": "ORDER_RECONCILED" if complete else "ORDER_ACCOUNTING_PENDING",
             "reference_id": str(order_id), "payload": event_payload}, now_ms,
        )
        if normalized:
            months = {datetime.fromtimestamp(fill.timestamp_ms / 1000, tz=timezone.utc).strftime("%Y-%m") for fill in normalized}
            for month in months:
                self.archive_month(month)
        return {"complete": complete, "order_id": str(order_id), "instrument": instrument,
                "status": order_record["status"], "fills_seen": len(normalized),
                "fills_inserted": inserted, "acc_fill_sz": str(order_fill_total)}


    @staticmethod
    def _month_bounds(month: str) -> tuple[int, int]:
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise ValueError("Mesiac musí mať formát YYYY-MM.")
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
        return int(start.timestamp() * 1000), int(end.timestamp() * 1000)

    def _tax_csv(self, rows: list[dict], fifo: dict[str, dict] | None = None) -> str:
        fifo = fifo or {}
        fields = [
            "Date (UTC)", "Integration Name", "Label", "Outgoing Asset", "Outgoing Amount",
            "Incoming Asset", "Incoming Amount", "Fee Asset", "Fee Amount", "Trx. ID", "Comments",
            "Type", "Asset", "OKX_Order_ID", "Client_Order_ID", "UTC_Time", "Quantity",
            "Net_Base_Qty", "Price", "Fee", "Fee_Currency", "Quote_Fee", "Quote_Value",
            "Account_Mode", "Source", "OKX_Trade_ID", "Rebate", "Rebate_Currency", "Accounting_Status",
            "FIFO_Cost_Basis_USDC", "Realized_PnL_USDC", "PnL_Status",
        ]
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            instrument = str(row.get("instrument") or "")
            base, quote = (instrument.split("-", 1) + [""])[:2]
            side = str(row.get("side") or "").upper()
            qty, price = Decimal(row["quantity"]), Decimal(row["price"])
            gross = qty * price
            fee = Decimal(row.get("fee") or "0")
            timestamp = int(row.get("timestamp_ms") or 0)
            dt = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
            date_text = dt.strftime("%d.%m.%Y %H:%M:%S")
            rebate = Decimal(row.get("rebate") or "0")
            rebate_currency = str(row.get("rebate_currency") or "").upper()
            base_rebate = rebate if rebate_currency == base.upper() else Decimal("0")
            quote_rebate = rebate if rebate_currency == quote.upper() else Decimal("0")
            if side == "BUY":
                # Keep fees in Blockpit's dedicated fee columns. A rebate is
                # an additional inflow/discount, so fold it into the relevant side.
                out_asset, out_amount = quote, gross - quote_rebate
                in_asset, in_amount = base, qty + base_rebate
            else:
                out_asset, out_amount = base, qty - base_rebate
                in_asset, in_amount = quote, gross + quote_rebate
            writer.writerow({
                "Date (UTC)": date_text, "Integration Name": "OKX", "Label": "Trade",
                "Outgoing Asset": out_asset, "Outgoing Amount": format(out_amount, "f"),
                "Incoming Asset": in_asset, "Incoming Amount": format(in_amount, "f"),
                "Fee Asset": row.get("fee_currency", ""), "Fee Amount": format(abs(fee), "f"),
                "Trx. ID": f"{instrument.upper()}:{row.get('trade_id') or row.get('order_id', '')}",
                "Comments": f"OKX_Order_ID={row.get('order_id','')}; Client_Order_ID={row.get('client_order_id','')}; Account=DEMO",
                "Type": side, "Asset": instrument, "OKX_Order_ID": row.get("order_id", ""),
                "Client_Order_ID": row.get("client_order_id", ""), "UTC_Time": dt.isoformat().replace("+00:00", "Z"),
                "Quantity": format(qty, "f"), "Net_Base_Qty": row.get("net_base_qty", ""),
                "Price": format(price, "f"), "Fee": format(fee, "f"), "Fee_Currency": row.get("fee_currency", ""),
                "Quote_Fee": "", "Quote_Value": format(gross, "f"), "Account_Mode": "DEMO",
                "Source": "BOTKO_OKX_FILL", "OKX_Trade_ID": row.get("trade_id", ""),
                "Rebate": row.get("rebate", "0"), "Rebate_Currency": row.get("rebate_currency", ""),
                "Accounting_Status": "CONFIRMED_OKX_FILL",
                "FIFO_Cost_Basis_USDC": fifo.get(f"{instrument.upper()}:{row.get('trade_id') or ''}", {}).get("cost_basis_usdc", ""),
                "Realized_PnL_USDC": fifo.get(f"{instrument.upper()}:{row.get('trade_id') or ''}", {}).get("realized_pnl_usdc", ""),
                "PnL_Status": fifo.get(f"{instrument.upper()}:{row.get('trade_id') or ''}", {}).get("status", "NOT_CALCULATED"),
            })
        return "\ufeff" + output.getvalue()

    def _fetch_account_bills_range(
        self, *, begin_ms: int, end_ms: int, ccy: str | None = None,
        inst_type: str | None = None, bill_type: str | None = None,
        max_pages_per_window: int = 50, max_total_pages: int = 500,
    ) -> tuple[list[dict], int, int]:
        """Fetch a bounded timestamp range, splitting saturated windows to avoid cursor truncation."""
        if begin_ms < 0 or end_ms < begin_ms:
            raise ValueError("Invalid account-bills timestamp range")
        if not 1 <= int(max_pages_per_window) <= 100:
            raise ValueError("max_pages_per_window must be between 1 and 100")
        if not 1 <= int(max_total_pages) <= 5000:
            raise ValueError("max_total_pages must be between 1 and 5000")
        total_pages = 0
        windows_scanned = 0

        def scan_window(window_begin: int, window_end: int) -> list[dict]:
            nonlocal total_pages, windows_scanned
            after = None
            window_rows: list[dict] = []
            for _ in range(int(max_pages_per_window)):
                if total_pages >= int(max_total_pages):
                    raise OKXError(
                        f"OKX account bills history exceeded the {int(max_total_pages)}-page total safety limit"
                    )
                time.sleep(0.4)  # OKX archive endpoint is limited to 5 requests per 2 seconds.
                response = self.okx.get_account_bills_page(
                    after=after, limit=100, ccy=ccy,
                    begin=str(window_begin), end=str(window_end),
                    inst_type=inst_type, bill_type=bill_type,
                )
                total_pages += 1
                batch = response.get("data") or []
                if not isinstance(batch, list):
                    raise OKXError("OKX account bills history returned invalid data")
                window_rows.extend(row for row in batch if isinstance(row, dict))
                if len(batch) < 100:
                    windows_scanned += 1
                    return window_rows
                next_after = str(batch[-1].get("billId") or "")
                if not next_after or next_after == after:
                    raise OKXError("OKX account bills pagination did not advance")
                after = next_after

            # A full final page means this time slice may still contain more rows.
            # Split the inclusive millisecond range and refetch both halves so no
            # records are silently omitted at the page cap.
            if window_begin >= window_end:
                raise OKXError(
                    "OKX account bills contain more than the per-window page limit at one timestamp"
                )
            midpoint = (window_begin + window_end) // 2
            left_rows = scan_window(window_begin, midpoint)
            right_rows = scan_window(midpoint + 1, window_end)
            return left_rows + right_rows

        rows = scan_window(int(begin_ms), int(end_ms))
        unique: dict[str, dict] = {}
        for row in rows:
            bill_id = str(row.get("billId") or "")
            if not bill_id:
                raise OKXError("OKX account bill row is missing billId")
            unique.setdefault(bill_id, row)
        return list(unique.values()), total_pages, windows_scanned

    def fetch_account_bills_archive(
        self, *, currencies: tuple[str, ...] = ("BTC", "ETH"), max_pages: int = 500,
    ) -> list[dict]:
        """Read only BTC/ETH account bills from the last 90 days, with adaptive time-window pagination."""
        if not 1 <= int(max_pages) <= 5000:
            raise ValueError("max_pages must be between 1 and 5000")
        normalized_currencies = tuple(dict.fromkeys(str(ccy).strip().upper() for ccy in currencies))
        if not normalized_currencies or any(not re.fullmatch(r"[A-Z0-9]{2,12}", ccy) for ccy in normalized_currencies):
            raise ValueError("account bills currencies contain an invalid currency code")
        if self.okx is None or not hasattr(self.okx, "get_account_bills_page"):
            raise OKXError("OKX account bills history is not available on this client")
        end_ms = int(time.time() * 1000)
        begin_ms = end_ms - 90 * 24 * 60 * 60 * 1000
        collected: list[dict] = []
        seen_ids: set[str] = set()
        for currency in normalized_currencies:
            rows, _, _ = self._fetch_account_bills_range(
                begin_ms=begin_ms, end_ms=end_ms, ccy=currency,
                max_pages_per_window=min(50, int(max_pages)),
                max_total_pages=int(max_pages),
            )
            for raw_row in rows:
                row = dict(raw_row)
                bill_id = str(row.get("billId") or "")
                if bill_id not in seen_ids:
                    seen_ids.add(bill_id)
                    row["_botko_source_endpoint"] = "/api/v5/account/bills-archive"
                    row["_botko_currency_filter"] = currency
                    collected.append(row)
        return collected

    def export_account_bills_archive_csv(self) -> str:
        """Export raw BTC/ETH OKX account bills, retaining all original fields."""
        rows = self.fetch_account_bills_archive()
        preferred = [
            "billId", "ts", "type", "subType", "ccy", "bal", "balChg",
            "sz", "px", "pnl", "fee", "mgnMode", "instId", "ordId",
            "tradeId", "notes", "_botko_source_endpoint", "_botko_currency_filter",
        ]
        all_fields = {key for row in rows for key in row}
        fields = [key for key in preferred if key in all_fields]
        fields.extend(sorted(all_fields - set(fields)))
        if not fields:
            fields = preferred
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return "\ufeff" + output.getvalue()

    def recent_account_bills_diagnostics(self, *, max_pages: int = 100) -> dict:
        """Read-only reconciliation of recent OKX account bills against retained fills."""
        if self.okx is None or not hasattr(self.okx, "get_account_bills_recent_page"):
            raise OKXError("OKX recent account bills endpoint is not available on this client")
        collected: list[dict] = []
        after = None
        pages = 0
        for _ in range(max(1, int(max_pages))):
            response = self.okx.get_account_bills_recent_page(after=after, limit=100)
            pages += 1
            batch = response.get("data") or []
            if not isinstance(batch, list):
                raise OKXError("OKX recent account bills returned invalid data")
            collected.extend(row for row in batch if isinstance(row, dict))
            if len(batch) < 100:
                break
            next_after = str(batch[-1].get("billId") or "")
            if not next_after or next_after == after:
                raise OKXError("OKX recent account bills pagination did not advance")
            after = next_after
        else:
            raise OKXError("OKX recent account bills exceeded pagination safety limit")

        def bill_key(row: dict) -> tuple[str, str, str] | None:
            instrument = str(row.get("instId") or "").upper()
            order_id = str(row.get("ordId") or "")
            trade_id = str(row.get("tradeId") or "")
            return (instrument, order_id, trade_id) if instrument and order_id and trade_id else None

        by_currency: dict[str, dict] = {}
        by_type_subtype: dict[str, int] = {}
        bill_ids: set[str] = set()
        bill_groups: dict[tuple[str, str, str], list[dict]] = {}
        for row in collected:
            ccy = str(row.get("ccy") or "").upper()
            if ccy:
                item = by_currency.setdefault(ccy, {"rows": 0, "balance_change_sum": "0"})
                item["rows"] += 1
                try:
                    item["_balance_change"] = item.get("_balance_change", Decimal("0")) + Decimal(str(row.get("balChg") or "0"))
                except (InvalidOperation, TypeError, ValueError):
                    item["balance_change_parse_errors"] = item.get("balance_change_parse_errors", 0) + 1
            subtype_key = f'{str(row.get("type") or "")}:{str(row.get("subType") or "")}'
            by_type_subtype[subtype_key] = by_type_subtype.get(subtype_key, 0) + 1
            if row.get("billId"):
                bill_ids.add(str(row["billId"]))
            key = bill_key(row)
            if key and str(row.get("type") or "") == "2":
                bill_groups.setdefault(key, []).append(row)

        for item in by_currency.values():
            total = item.pop("_balance_change", None)
            if total is not None:
                item["balance_change_sum"] = str(total)

        local_rows = self.store.list_accounting_discovery_fills() if self.store is not None else []
        local_key_counts: dict[tuple[str, str, str], int] = {}
        local_bill_ids: set[str] = set()
        for row in local_rows:
            instrument = str(row.get("_botko_instrument") or row.get("instId") or "").upper()
            order_id = str(row.get("_botko_order_id") or row.get("ordId") or "")
            trade_id = str(row.get("tradeId") or "")
            if instrument and order_id and trade_id:
                key = (instrument, order_id, trade_id)
                local_key_counts[key] = local_key_counts.get(key, 0) + 1
            if row.get("billId"):
                local_bill_ids.add(str(row["billId"]))

        bill_keys = set(bill_groups)
        bill_order_ids = {key[1] for key in bill_keys}
        bill_trade_ids = {key[2] for key in bill_keys}
        local_keys = set(local_key_counts)
        matched_keys = bill_keys & local_keys
        bill_only = sorted(bill_keys - local_keys)
        local_only = sorted(local_keys - bill_keys)
        group_sizes: dict[str, int] = {}
        for rows in bill_groups.values():
            label = str(len(rows))
            group_sizes[label] = group_sizes.get(label, 0) + 1

        # Compare actual OKX bill values with the retained raw fill for each
        # exact compound key. This is diagnostic only; it never mutates ledger data.
        local_rows_by_key: dict[tuple[str, str, str], list[dict]] = {}
        for row in local_rows:
            instrument = str(row.get("_botko_instrument") or row.get("instId") or "").upper()
            order_id = str(row.get("_botko_order_id") or row.get("ordId") or "")
            trade_id = str(row.get("tradeId") or "")
            if instrument and order_id and trade_id:
                local_rows_by_key.setdefault((instrument, order_id, trade_id), []).append(row)

        value_checks = {
            "matched_groups_compared": 0,
            "duplicate_local_groups_skipped": 0,
            "missing_base_bill_groups": 0,
            "missing_quote_bill_groups": 0,
            "quantity_mismatches": 0,
            "price_mismatches": 0,
            "quote_value_mismatches": 0,
            "fee_mismatches": 0,
            "base_balance_change_mismatches": 0,
        }
        value_examples: list[dict] = []
        value_mismatch_keys: set[tuple[str, str, str]] = set()

        def decimal_value(value):
            try:
                parsed = Decimal(str(value))
                return parsed if parsed.is_finite() else None
            except (InvalidOperation, TypeError, ValueError):
                return None

        def record_value_issue(kind: str, key: tuple[str, str, str], **details):
            value_checks[kind] += 1
            value_mismatch_keys.add(key)
            if len(value_examples) < 50:
                value_examples.append({
                    "instId": key[0], "ordId": key[1], "tradeId": key[2],
                    "issue": kind, **details,
                })

        for key in sorted(matched_keys):
            matching_local_rows = local_rows_by_key.get(key, [])
            if len(matching_local_rows) != 1:
                value_checks["duplicate_local_groups_skipped"] += 1
                continue
            local = matching_local_rows[0]
            bill_rows = bill_groups[key]
            base_ccy, quote_ccy = key[0].split("-", 1)
            base_rows = [row for row in bill_rows if str(row.get("ccy") or "").upper() == base_ccy]
            quote_rows = [row for row in bill_rows if str(row.get("ccy") or "").upper() == quote_ccy]
            if len(base_rows) != 1:
                record_value_issue("missing_base_bill_groups", key, rows=len(base_rows))
                continue
            if len(quote_rows) != 1:
                record_value_issue("missing_quote_bill_groups", key, rows=len(quote_rows))
                continue
            base_bill, quote_bill = base_rows[0], quote_rows[0]
            value_checks["matched_groups_compared"] += 1

            local_qty = decimal_value(local.get("fillSz"))
            local_px = decimal_value(local.get("fillPx"))
            bill_qty = decimal_value(base_bill.get("sz"))
            bill_px = decimal_value(base_bill.get("px"))
            bill_quote = decimal_value(quote_bill.get("sz"))
            local_quote = local_qty * local_px if local_qty is not None and local_px is not None else None
            if local_qty is None or bill_qty is None or local_qty != bill_qty:
                record_value_issue("quantity_mismatches", key,
                                   local_fillSz=local.get("fillSz"), okx_base_bill_sz=base_bill.get("sz"))
            if local_px is None or bill_px is None or local_px != bill_px:
                record_value_issue("price_mismatches", key,
                                   local_fillPx=local.get("fillPx"), okx_bill_px=base_bill.get("px"))
            if local_quote is None or bill_quote is None or local_quote != bill_quote:
                record_value_issue("quote_value_mismatches", key,
                                   local_fillSz_times_fillPx=str(local_quote) if local_quote is not None else None,
                                   okx_quote_bill_sz=quote_bill.get("sz"))

            local_fee = decimal_value(local.get("fee"))
            fee_ccy = str(local.get("feeCcy") or "").upper()
            bill_fee = Decimal("0")
            for bill_row in bill_rows:
                if str(bill_row.get("ccy") or "").upper() == fee_ccy:
                    parsed_fee = decimal_value(bill_row.get("fee"))
                    if parsed_fee is not None:
                        bill_fee += parsed_fee
            if local_fee is None or (local_fee != 0 and not fee_ccy) or local_fee != bill_fee:
                record_value_issue("fee_mismatches", key,
                                   local_fee=local.get("fee"), local_feeCcy=fee_ccy,
                                   okx_bill_fee=str(bill_fee), bill_fee_currency=fee_ccy or None)

            side = str(local.get("side") or "").lower()
            expected_base_change = None
            base_fee = local_fee if fee_ccy == base_ccy and local_fee is not None else Decimal("0")
            if local_qty is not None and side == "buy":
                expected_base_change = local_qty + base_fee
            elif local_qty is not None and side == "sell":
                expected_base_change = -(local_qty - base_fee)
            actual_base_change = decimal_value(base_bill.get("balChg"))
            if (expected_base_change is None or actual_base_change is None
                    or expected_base_change != actual_base_change):
                record_value_issue("base_balance_change_mismatches", key,
                                   local_expected_base_balChg=str(expected_base_change) if expected_base_change is not None else None,
                                   okx_base_balChg=base_bill.get("balChg"))

        def key_sample(keys: list[tuple[str, str, str]], limit: int = 50) -> list[dict]:
            return [
                {"instId": key[0], "ordId": key[1], "tradeId": key[2]}
                for key in keys[:limit]
            ]

        timestamps = [int(row.get("ts") or 0) for row in collected if str(row.get("ts") or "").isdigit()]
        return {
            "mode": "DEMO",
            "source": "OKX /api/v5/account/bills (last 7 days)",
            "pages_fetched": pages,
            "rows": len(collected),
            "earliest_ts_ms": min(timestamps) if timestamps else None,
            "latest_ts_ms": max(timestamps) if timestamps else None,
            "by_currency": dict(sorted(by_currency.items())),
            "by_type_subtype": dict(sorted(by_type_subtype.items())),
            "matched_local_fills": {
                "local_fill_rows": len(local_rows),
                "matched_bill_id_rows": sum(1 for row in local_rows if row.get("billId") and str(row.get("billId")) in bill_ids),
                "matched_order_id_rows": sum(1 for row in local_rows if row.get("ordId") and str(row.get("ordId")) in bill_order_ids),
                "matched_trade_id_rows": sum(1 for row in local_rows if row.get("tradeId") and str(row.get("tradeId")) in bill_trade_ids),
                "matched_order_id_rows_legacy": sum(1 for row in local_rows if row.get("ordId") and str(row.get("ordId")) in bill_order_ids),
                "matched_trade_id_rows_legacy": sum(1 for row in local_rows if row.get("tradeId") and str(row.get("tradeId")) in bill_trade_ids),
                "matched_compound_trade_keys": len(matched_keys),
                "local_compound_trade_keys": len(local_keys),
                "local_rows_with_duplicate_compound_key": sum(1 for count in local_key_counts.values() if count > 1),
                "matched_bill_id_values": len(local_bill_ids & bill_ids),
            },
            "trade_reconciliation": {
                "okx_trade_groups": len(bill_keys),
                "local_trade_groups": len(local_keys),
                "matched_trade_groups": len(matched_keys),
                "okx_groups_without_local_fill": len(bill_only),
                "local_groups_without_okx_bill": len(local_only),
                "okx_bill_rows_per_trade_group": dict(sorted(group_sizes.items())),
                "groups_with_two_bill_rows": sum(1 for rows in bill_groups.values() if len(rows) == 2),
                "groups_with_one_bill_row": sum(1 for rows in bill_groups.values() if len(rows) == 1),
                "groups_with_more_than_two_bill_rows": sum(1 for rows in bill_groups.values() if len(rows) > 2),
                "okx_groups_without_local_fill_examples": key_sample(bill_only),
                "local_groups_without_okx_bill_examples": key_sample(local_only),
                "note": "Groups use the compound key instId + ordId + tradeId. Two bill rows are a structural observation, not proof of matching quantities or fees. Missing groups can reflect the different 7-day bills and retained-fill history windows.",
            },
            "fill_value_reconciliation": {
                **value_checks,
                "mismatch_groups": len(value_mismatch_keys),
                "examples_limit": 50,
                "examples": value_examples,
                "note": "Compares exact Decimal values from OKX account bills with retained raw OKX fills. Bill fees are attributed to the bill row currency because account-bill feeCcy may be absent. This is diagnostic only; no ledger rows are changed.",
            },
            "sample_rows": [
                {key: row.get(key) for key in ("billId", "ts", "ccy", "balChg", "type", "subType", "instId", "ordId", "tradeId", "sz", "px", "fee", "feeCcy", "notes")}
                for row in collected[:30]
            ],
            "note": "Read-only diagnostic. No bills are inserted as fills, and account balance changes are not automatically treated as deposits, acquisitions, or FIFO cost basis.",
        }

    def historical_account_bills_reconciliation(
        self, *, days_back: int = 90, start_ms: int | None = None,
        end_ms: int | None = None, max_pages_per_window: int = 50,
        max_total_pages: int = 100, include_unmatched_details: bool = False,
    ) -> dict:
        """Read-only, resumable reconciliation of SPOT trade bills in bounded hourly windows."""
        if self.okx is None or not hasattr(self.okx, "get_account_bills_page"):
            raise OKXError("OKX account bills archive is not available on this client")
        if not 1 <= int(days_back) <= 90:
            raise ValueError("days_back must be between 1 and 90")
        if (start_ms is None) != (end_ms is None):
            raise ValueError("start_ms and end_ms must be supplied together")
        now_ms = int(time.time() * 1000)
        requested_end_ms = int(end_ms) if end_ms is not None else now_ms
        requested_begin_ms = (
            int(start_ms) if start_ms is not None
            else requested_end_ms - int(days_back) * 24 * 60 * 60 * 1000
        )
        archive_floor_ms = requested_end_ms - 90 * 24 * 60 * 60 * 1000
        if requested_begin_ms < archive_floor_ms or requested_end_ms > now_ms:
            raise ValueError("The requested range must be within the last 90 days")
        if requested_begin_ms < 0 or requested_end_ms < requested_begin_ms:
            raise ValueError("Invalid historical bills timestamp range")
        if not 1 <= int(max_pages_per_window) <= 100:
            raise ValueError("max_pages_per_window must be between 1 and 100")
        if not 1 <= int(max_total_pages) <= 200:
            raise ValueError("max_total_pages must be between 1 and 200")

        total_pages = 0
        windows_scanned = 0
        collected: list[dict] = []
        next_start_ms = None
        scanned_end_ms = requested_begin_ms - 1
        hour_ms = 60 * 60 * 1000

        class PageBudgetReached(Exception):
            pass

        def scan_window(window_begin: int, window_end: int) -> list[dict]:
            nonlocal total_pages, windows_scanned
            after = None
            window_rows: list[dict] = []
            for _ in range(int(max_pages_per_window)):
                if total_pages >= int(max_total_pages):
                    raise PageBudgetReached()
                time.sleep(0.4)  # OKX archive endpoint is rate limited.
                response = self.okx.get_account_bills_page(
                    after=after, limit=100, begin=str(window_begin),
                    end=str(window_end), inst_type="SPOT", bill_type="2",
                )
                total_pages += 1
                batch = response.get("data") or []
                if not isinstance(batch, list):
                    raise OKXError("OKX account bills history returned invalid data")
                window_rows.extend(row for row in batch if isinstance(row, dict))
                if len(batch) < 100:
                    windows_scanned += 1
                    return window_rows
                next_after = str(batch[-1].get("billId") or "")
                if not next_after or next_after == after:
                    raise OKXError("OKX account bills pagination did not advance")
                after = next_after

            # Split an unusually dense time slice; no rows from the parent scan
            # are retained, so the child scans remain complete and deduplicated.
            if window_begin >= window_end:
                raise OKXError(
                    "OKX account bills contain more than the per-window page limit at one timestamp"
                )
            midpoint = (window_begin + window_end) // 2
            return (
                scan_window(window_begin, midpoint)
                + scan_window(midpoint + 1, window_end)
            )

        cursor = requested_begin_ms
        while cursor <= requested_end_ms:
            slice_end = min(cursor + hour_ms - 1, requested_end_ms)
            completed_windows_before = windows_scanned
            try:
                collected.extend(scan_window(cursor, slice_end))
            except PageBudgetReached:
                # The current hour is deliberately retried from its beginning on
                # the next request; incomplete rows from it are never reported.
                windows_scanned = completed_windows_before
                next_start_ms = cursor
                break
            scanned_end_ms = slice_end
            cursor = slice_end + 1

        unique_bills: dict[str, dict] = {}
        for row in collected:
            bill_id = str(row.get("billId") or "")
            if not bill_id:
                raise OKXError("OKX account bill row is missing billId")
            unique_bills.setdefault(bill_id, row)
        bills = list(unique_bills.values())
        complete = next_start_ms is None

        def compound_key(row: dict) -> tuple[str, str, str] | None:
            instrument = str(row.get("instId") or row.get("_botko_instrument") or "").upper()
            order_id = str(row.get("ordId") or row.get("_botko_order_id") or "")
            trade_id = str(row.get("tradeId") or "")
            return (instrument, order_id, trade_id) if instrument and order_id and trade_id else None

        bill_groups: dict[tuple[str, str, str], list[dict]] = {}
        by_currency: dict[str, int] = {}
        for row in bills:
            currency = str(row.get("ccy") or "").upper()
            if currency:
                by_currency[currency] = by_currency.get(currency, 0) + 1
            key = compound_key(row)
            if str(row.get("type") or "") == "2" and key:
                bill_groups.setdefault(key, []).append(row)

        local_rows = self.store.list_accounting_discovery_fills() if self.store is not None else []
        local_groups: dict[tuple[str, str, str], list[dict]] = {}
        for row in local_rows:
            key = compound_key(row)
            if key:
                local_groups.setdefault(key, []).append(row)

        local_scanned: set[tuple[str, str, str]] = set()
        local_remaining: set[tuple[str, str, str]] = set()
        local_outside: set[tuple[str, str, str]] = set()
        local_other_archive: set[tuple[str, str, str]] = set()
        local_unknown: set[tuple[str, str, str]] = set()
        for key, group in local_groups.items():
            timestamps = []
            for row in group:
                try:
                    value = int(row.get("fillTime") or row.get("ts") or 0)
                    if value > 0:
                        timestamps.append(value)
                except (TypeError, ValueError):
                    pass
            if not timestamps:
                local_unknown.add(key)
            elif not any(archive_floor_ms <= value <= now_ms for value in timestamps):
                local_outside.add(key)
            elif any(requested_begin_ms <= value <= scanned_end_ms for value in timestamps):
                local_scanned.add(key)
            elif any(max(requested_begin_ms, scanned_end_ms + 1) <= value <= requested_end_ms for value in timestamps):
                local_remaining.add(key)
            else:
                # A continuation request may start after earlier chunks already
                # scanned; these fills are in the archive but outside this chunk.
                local_other_archive.add(key)

        bill_keys = set(bill_groups)
        matched = bill_keys & local_groups.keys()
        bill_only = sorted(bill_keys - local_groups.keys())
        local_only_scanned = sorted(local_scanned - bill_keys)

        def examples(keys: list[tuple[str, str, str]], limit: int = 50) -> list[dict]:
            return [{"instId": key[0], "ordId": key[1], "tradeId": key[2]} for key in keys[:limit]]

        unmatched_details = []
        if include_unmatched_details:
            detail_fields = (
                "billId", "ts", "type", "subType", "ccy", "instId",
                "ordId", "tradeId", "sz", "px", "fee", "feeCcy",
                "balChg", "notes",
            )
            for key in bill_only:
                unmatched_details.append({
                    "instId": key[0],
                    "ordId": key[1],
                    "tradeId": key[2],
                    "bill_rows": [
                        {field: row.get(field) for field in detail_fields}
                        for row in bill_groups[key]
                    ],
                })

        timestamps = [
            int(row.get("ts")) for row in bills
            if str(row.get("ts") or "").isdigit()
        ]
        return {
            "mode": "DEMO",
            "source": "OKX /api/v5/account/bills-archive (SPOT trade bills, maximum last 3 months)",
            "complete": complete,
            "requested_days_back": int(days_back) if start_ms is None else None,
            "requested_window_start_ms": requested_begin_ms,
            "requested_window_end_ms": requested_end_ms,
            "scanned_window_start_ms": requested_begin_ms,
            "scanned_window_end_ms": scanned_end_ms if scanned_end_ms >= requested_begin_ms else None,
            "next_start_ms": next_start_ms,
            "pages_fetched": total_pages,
            "time_windows_scanned": windows_scanned,
            "bill_rows": len(bills),
            "bill_trade_groups": len(bill_keys),
            "bill_rows_by_currency": dict(sorted(by_currency.items())),
            "local_fill_rows": len(local_rows),
            "local_trade_groups_total": len(local_groups),
            "local_trade_groups_in_scanned_window": len(local_scanned),
            "local_trade_groups_remaining_unscanned": len(local_remaining),
            "local_trade_groups_outside_archive_window": len(local_outside),
            "local_trade_groups_in_other_scanned_chunks": len(local_other_archive),
            "local_trade_groups_with_unknown_time": len(local_unknown),
            "matched_trade_groups": len(matched),
            "okx_groups_without_local_fill": len(bill_only),
            "local_groups_in_window_without_okx_bill": len(local_only_scanned),
            "local_groups_outside_window_without_okx_bill": len(local_outside - bill_keys),
            "local_groups_unknown_time_without_okx_bill": len(local_unknown - bill_keys),
            "okx_groups_without_local_fill_examples": examples(bill_only),
            "okx_groups_without_local_fill_details_count": len(unmatched_details),
            "okx_groups_without_local_fill_details": unmatched_details,
            "local_groups_in_window_without_okx_bill_examples": examples(local_only_scanned),
            "note": (
                "This is a read-only chunk. If complete is false, repeat the same endpoint "
                "with start_ms=next_start_ms and the unchanged end_ms. The current unfinished "
                "hour is retried from its beginning; no incomplete-hour rows are included. "
                "No bills are inserted as fills and no ledger, FIFO, cost basis, or tax records "
                "are changed."
            ),
            "bill_timestamp_range_ms": {
                "earliest": min(timestamps) if timestamps else None,
                "latest": max(timestamps) if timestamps else None,
            },
        }

    def account_bills_diagnostics(self) -> dict:
        """Summarize BTC/ETH balance changes without treating credits as tax cost basis."""
        rows = self.fetch_account_bills_archive()
        by_currency: dict[str, dict] = {}
        by_type: dict[str, int] = {}
        for row in rows:
            ccy = str(row.get("ccy") or row.get("_botko_currency_filter") or "").upper()
            typ = str(row.get("type") or "")
            subtype = str(row.get("subType") or "")
            if ccy:
                item = by_currency.setdefault(ccy, {"rows": 0, "balance_change_sum": "0"})
                item["rows"] += 1
                try:
                    from decimal import Decimal
                    item["_balance_change"] = item.get("_balance_change", Decimal("0")) + Decimal(str(row.get("balChg") or "0"))
                except Exception:
                    item["balance_change_parse_errors"] = item.get("balance_change_parse_errors", 0) + 1
            key = f"{typ}:{subtype}"
            by_type[key] = by_type.get(key, 0) + 1
        for item in by_currency.values():
            total = item.pop("_balance_change", None)
            if total is not None:
                item["balance_change_sum"] = str(total)
        timestamps = [int(row.get("ts") or 0) for row in rows if str(row.get("ts") or "").isdigit()]
        return {
            "mode": "DEMO",
            "source": "OKX /api/v5/account/bills-archive filtered separately by BTC and ETH",
            "rows": len(rows),
            "earliest_ts_ms": min(timestamps) if timestamps else None,
            "latest_ts_ms": max(timestamps) if timestamps else None,
            "by_currency": dict(sorted(by_currency.items())),
            "by_type_subtype": dict(sorted(by_type.items())),
            "btc_eth_rows": {
                ccy: by_currency.get(ccy, {"rows": 0, "balance_change_sum": "0"})
                for ccy in ("BTC", "ETH")
            },
            "note": "This diagnostic retrieves BTC and ETH balance changes only. A credited asset does not automatically establish tax cost basis.",
        }

    def accounting_diagnostics_summary(self) -> dict:
        """Summarize persisted raw discovery rows against the normalized tax ledger."""
        raw_rows = self.store.list_accounting_discovery_fills()
        ledger_rows = self.store.list_fills()
        cutoff_ms = int(datetime(2026, 10, 28, tzinfo=timezone.utc).timestamp() * 1000)

        def row_timestamp(row: dict) -> int:
            try:
                return int(row.get("fillTime") or row.get("ts") or 0)
            except (TypeError, ValueError):
                return 0

        raw_by_instrument: dict[str, int] = {}
        raw_before_cutoff = {"BTC-USDC": 0, "ETH-USDC": 0}
        raw_earliest = None
        raw_latest = None
        raw_trade_keys = set()
        for row in raw_rows:
            instrument = str(row.get("_botko_instrument") or row.get("instId") or "").upper()
            if instrument:
                raw_by_instrument[instrument] = raw_by_instrument.get(instrument, 0) + 1
            timestamp_ms = row_timestamp(row)
            if timestamp_ms > 0:
                raw_earliest = timestamp_ms if raw_earliest is None else min(raw_earliest, timestamp_ms)
                raw_latest = timestamp_ms if raw_latest is None else max(raw_latest, timestamp_ms)
            if instrument in raw_before_cutoff and 0 < timestamp_ms < cutoff_ms:
                raw_before_cutoff[instrument] += 1
            trade_id = str(row.get("tradeId") or "")
            if instrument and trade_id:
                raw_trade_keys.add((instrument, trade_id))

        ledger_by_instrument: dict[str, int] = {}
        ledger_before_cutoff = {"BTC-USDC": 0, "ETH-USDC": 0}
        for row in ledger_rows:
            instrument = str(row.get("instrument") or "").upper()
            ledger_by_instrument[instrument] = ledger_by_instrument.get(instrument, 0) + 1
            timestamp_ms = int(row.get("timestamp_ms") or 0)
            if instrument in ledger_before_cutoff and 0 < timestamp_ms < cutoff_ms:
                ledger_before_cutoff[instrument] += 1

        # Recompute FIFO from the complete persisted DEMO ledger and expose
        # exact matched/shortfall quantities. This is diagnostic only: it does
        # not add an assumed opening balance or invent acquisition cost.
        fifo_results = calculate_fifo_realized_pnl(ledger_rows)
        fifo_by_status: dict[str, int] = {}
        fifo_by_instrument: dict[str, dict] = {}
        shortfall_examples: list[dict] = []
        unknown_cost_rows = 0
        for key, result in fifo_results.items():
            instrument, trade_id = key.rsplit(":", 1)
            status = str(result.get("status") or "UNKNOWN")
            fifo_by_status[status] = fifo_by_status.get(status, 0) + 1
            instrument_summary = fifo_by_instrument.setdefault(instrument, {
                "rows": 0, "by_status": {}, "shortfall_rows": 0,
                "shortfall_base_qty": "0", "unknown_cost_rows": 0,
                "incomplete_cost_basis_rows": 0,
            })
            instrument_summary["rows"] += 1
            instrument_summary["by_status"][status] = instrument_summary["by_status"].get(status, 0) + 1
            shortfall_qty = Decimal(str(result.get("shortfall_base_qty") or "0"))
            if shortfall_qty > 0:
                instrument_summary["shortfall_rows"] += 1
                current = Decimal(instrument_summary["shortfall_base_qty"])
                instrument_summary["shortfall_base_qty"] = format(current + shortfall_qty, "f")
                if len(shortfall_examples) < 100:
                    source_row = next((row for row in ledger_rows
                                       if str(row.get("instrument") or "").upper() == instrument
                                       and str(row.get("trade_id") or "") == trade_id), {})
                    shortfall_examples.append({
                        "account_mode": str(source_row.get("account_mode") or "DEMO"),
                        "instrument": instrument,
                        "trade_id": trade_id,
                        "order_id": str(source_row.get("order_id") or ""),
                        "timestamp_ms": int(source_row.get("timestamp_ms") or 0),
                        "requested_base_qty": result.get("requested_base_qty", ""),
                        "matched_base_qty": result.get("matched_base_qty", ""),
                        "shortfall_base_qty": result.get("shortfall_base_qty", ""),
                        "fifo_status": status,
                    })
            matched_cost_known = str(
                result.get("matched_cost_basis_known", result.get("cost_basis_known", "true"))
            ).lower() == "true"
            full_cost_known = str(
                result.get("full_cost_basis_known", result.get("cost_basis_known", "true"))
            ).lower() == "true"
            if not matched_cost_known:
                unknown_cost_rows += 1
                instrument_summary["unknown_cost_rows"] += 1
            if not full_cost_known:
                instrument_summary["incomplete_cost_basis_rows"] += 1

        movement_rows = self.store.list_movements()
        movement_by_asset: dict[str, dict] = {}
        for movement in movement_rows:
            asset = str(movement.get("asset") or "").upper()
            summary = movement_by_asset.setdefault(asset, {"rows": 0, "net_amount": "0"})
            summary["rows"] += 1
            net = Decimal(summary["net_amount"])
            amount = Decimal(str(movement.get("amount") or "0"))
            fee = Decimal(str(movement.get("fee") or "0"))
            movement_type = str(movement.get("movement_type") or "").upper()
            if movement_type in {"WITHDRAWAL", "INTERNAL_TRANSFER_OUT"}:
                net -= amount + (fee if str(movement.get("fee_asset") or asset).upper() == asset else Decimal("0"))
            else:
                net += amount
            summary["net_amount"] = format(net, "f")

        return {
            "mode": "DEMO",
            "source": "OKX fills-history rows retained in Botko SQLite accounting_sync_queue",
            "queue": self.store.accounting_order_queue_summary(),
            "runtime_storage": self.store.runtime_storage_diagnostics(),
            "raw_discovery_fill_rows": len(raw_rows),
            "raw_unique_instrument_trade_ids": len(raw_trade_keys),
            "raw_by_instrument": dict(sorted(raw_by_instrument.items())),
            "raw_earliest_fill_time_ms": raw_earliest,
            "raw_latest_fill_time_ms": raw_latest,
            "raw_btc_eth_before_2026_10_28": raw_before_cutoff,
            "normalized_ledger_fill_rows": len(ledger_rows),
            "normalized_ledger_by_instrument": dict(sorted(ledger_by_instrument.items())),
            "normalized_btc_eth_before_2026_10_28": ledger_before_cutoff,
            "fifo": {
                "account_mode": "DEMO",
                "rows_calculated": len(fifo_results),
                "by_status": dict(sorted(fifo_by_status.items())),
                "by_instrument": dict(sorted(fifo_by_instrument.items())),
                "inventory_shortfall_rows": sum(int(item["shortfall_rows"]) for item in fifo_by_instrument.values()),
                "unknown_cost_rows": unknown_cost_rows,
                "incomplete_cost_basis_rows": sum(
                    int(item["incomplete_cost_basis_rows"]) for item in fifo_by_instrument.values()
                ),
                "shortfall_examples_limit": 100,
                "shortfall_examples": shortfall_examples,
                "note": "unknown_cost_rows counts rows where the matched portion has unknown cost. incomplete_cost_basis_rows also includes sales with an inventory shortfall, even when the matched portion has known cost. No opening balance or acquisition cost is assumed.",
            },
            "account_movements": {
                "account_mode": "DEMO",
                "rows": len(movement_rows),
                "by_asset": dict(sorted(movement_by_asset.items())),
                "note": "Movement net amounts are informational only; transfers/deposits are not automatically assigned tax cost basis.",
            },
            "note": "This export contains only OKX rows already retained by Botko; it cannot recover history the OKX API did not return.",
        }

    def export_accounting_discovery_csv(self) -> str:
        """Export original OKX discovery rows plus Botko queue provenance."""
        rows = self.store.list_accounting_discovery_fills()
        metadata_fields = [
            "_botko_instrument", "_botko_order_id",
            "_botko_queue_status", "_botko_queue_attempts",
            "_botko_queue_last_error",
        ]
        preferred = [
            "instId", "ordId", "tradeId", "clOrdId", "side",
            "fillSz", "fillPx", "fee", "feeCcy", "rebate",
            "rebateCcy", "fillTime", "ts", "billId",
        ]
        raw_fields = sorted({key for row in rows for key in row if key not in metadata_fields})
        fields = [key for key in preferred if key in raw_fields]
        fields.extend(key for key in raw_fields if key not in fields)
        fields.extend(key for key in metadata_fields if any(key in row for row in rows))
        if not fields:
            fields = preferred + metadata_fields
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return "\ufeff" + output.getvalue()


    def export_tax_csv(self, month: str | None = None) -> str:
        # FIFO must be reconstructed from the complete persisted history, not just
        # the selected month, otherwise lots bought in earlier months disappear.
        all_rows = self.store.list_fills()
        fifo = calculate_fifo_realized_pnl(all_rows)
        if month:
            start, end = self._month_bounds(month)
            rows = [row for row in all_rows if start <= int(row.get("timestamp_ms") or 0) < end]
        else:
            rows = all_rows
        return self._tax_csv(rows, fifo)

    def archive_month(self, month: str) -> str:
        start, end = self._month_bounds(month)
        all_rows = self.store.list_fills()
        rows = [row for row in all_rows if start <= int(row.get("timestamp_ms") or 0) < end]
        fifo = calculate_fifo_realized_pnl(all_rows)
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"BOTKO_OKX_{month}.csv"
        content = self._tax_csv(rows, fifo)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(content, encoding="utf-8", newline="")
        os.replace(temp, path)
        return str(path)

    def list_tax_archives(self) -> list[dict]:
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        if not directory.exists():
            return []
        result = []
        for path in sorted(directory.glob("BOTKO_OKX_20??-??.csv"), reverse=True):
            month = path.stem.removeprefix("BOTKO_OKX_")
            try:
                self._month_bounds(month)
            except ValueError:
                continue
            if path.is_file():
                result.append({"month": month, "size_bytes": path.stat().st_size})
        return result

    def rebuild_monthly_archives(self) -> dict:
        """Recreate missing or stale month archives from authoritative SQLite history."""
        fills = self.store.list_fills()
        movements = self.store.list_movements()
        fill_months = {
            datetime.fromtimestamp(int(row["timestamp_ms"]) / 1000, tz=timezone.utc).strftime("%Y-%m")
            for row in fills if int(row.get("timestamp_ms") or 0) > 0
        }
        movement_months = {
            datetime.fromtimestamp(int(row["timestamp_ms"]) / 1000, tz=timezone.utc).strftime("%Y-%m")
            for row in movements if int(row.get("timestamp_ms") or 0) > 0
        }
        for month in sorted(fill_months):
            self.archive_month(month)
        for month in sorted(movement_months):
            self.archive_movements_month(month)
        return {"tax_months": len(fill_months), "movement_months": len(movement_months)}

    def read_tax_archive(self, month: str) -> str:
        self._month_bounds(month)
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        path = directory / f"BOTKO_OKX_{month}.csv"
        if not path.is_file():
            self.archive_month(month)
        return path.read_text(encoding="utf-8")


    def _fetch_asset_history(self, kind: str, days_back: int) -> dict:
        """Fetch asset history and retain diagnostics before applying business filters."""
        start_ms = int((time.time() - max(1, days_back) * 86400) * 1000)
        after = None
        collected: list[dict] = []
        pages = 0
        for _ in range(100):
            response = self.okx.get_asset_history_page(kind, after=after, limit=100)
            pages += 1
            batch = response.get("data") or []
            if not isinstance(batch, list):
                raise OKXError(f"OKX {kind} history returned invalid data")
            collected.extend(row for row in batch if isinstance(row, dict))
            if len(batch) < 100:
                break
            oldest = int(batch[-1].get("ts") or 0)
            if oldest and oldest < start_ms:
                break
            next_after = str(batch[-1].get("ts") or "")
            if not next_after or next_after == after:
                raise OKXError(f"OKX {kind} history pagination did not advance; no rows were committed")
            after = next_after
        else:
            raise OKXError(f"OKX {kind} history exceeded pagination safety limit")
        state_counts: dict[str, int] = {}
        unique: dict[str, dict] = {}
        in_window = 0
        for row in collected:
            ts = int(row.get("ts") or 0)
            if not ts or ts < start_ms:
                continue
            in_window += 1
            # Status distribution is limited to the requested time window;
            # raw_rows still reports every row received from the paginated API.
            state = str(row.get("state", "missing"))
            state_counts[state] = state_counts.get(state, 0) + 1
            ident = str(row.get("depId") or row.get("wdId") or row.get("id") or row.get("txId") or "")
            if ident:
                unique[ident] = row
        return {
            "rows": list(unique.values()), "raw_rows": len(collected),
            "pages": pages, "state_counts": state_counts,
            "in_window_rows": in_window, "unique_rows": len(unique),
            "window_start_ms": start_ms,
        }

    def sync_account_movements(self, days_back: int = 90) -> dict:
        """Synchronize completed deposits/withdrawals and internal transfers, idempotently."""
        deposit_result = self._fetch_asset_history("deposit", days_back)
        withdrawal_result = self._fetch_asset_history("withdrawal", days_back)
        deposits = deposit_result["rows"]
        withdrawals = withdrawal_result["rows"]
        rows: list[dict] = []
        eligible_deposits = 0
        eligible_withdrawals = 0
        for item in deposits:
            state = str(item.get("state", ""))
            if state not in {"1", "2"}:
                continue
            movement_id = str(item.get("depId") or item.get("txId") or "")
            if not movement_id:
                continue
            asset = str(item.get("ccy") or "").upper()
            amount = _decimal(item.get("amt"), "deposit amt", allow_zero=False)
            timestamp_ms = int(item.get("ts") or 0)
            if not asset or timestamp_ms <= 0:
                raise OKXError("OKX deposit history row is missing asset or timestamp")
            eligible_deposits += 1
            rows.append({
                "movement_id": movement_id,
                "movement_type": "INTERNAL_TRANSFER_IN" if str(item.get("type", "")) == "3" else "DEPOSIT",
                "asset": asset, "amount": str(amount), "fee": "0", "fee_asset": asset, "status": state,
                "transaction_id": str(item.get("txId") or ""), "okx_type": str(item.get("type") or ""),
                "related_id": str(item.get("fromWdId") or ""), "timestamp_ms": timestamp_ms,
            })
        for item in withdrawals:
            state = str(item.get("state", ""))
            if state != "2":
                continue
            movement_id = str(item.get("wdId") or item.get("txId") or "")
            if not movement_id:
                continue
            asset = str(item.get("ccy") or "").upper()
            amount = _decimal(item.get("amt"), "withdrawal amt", allow_zero=False)
            fee = _decimal(item.get("fee", "0") or "0", "withdrawal fee")
            timestamp_ms = int(item.get("ts") or 0)
            if not asset or timestamp_ms <= 0:
                raise OKXError("OKX withdrawal history row is missing asset or timestamp")
            eligible_withdrawals += 1
            rows.append({
                "movement_id": movement_id,
                "movement_type": "INTERNAL_TRANSFER_OUT" if str(item.get("type", "")) == "3" else "WITHDRAWAL",
                "asset": asset, "amount": str(amount), "fee": str(fee),
                "fee_asset": str(item.get("feeCcy") or asset).upper(),
                "status": state, "transaction_id": str(item.get("txId") or ""),
                "okx_type": str(item.get("type") or ""), "related_id": str(item.get("clientId") or ""),
                "timestamp_ms": timestamp_ms,
            })
        inserted = self.store.persist_movements(rows) if rows else 0
        months = {datetime.fromtimestamp(int(row["timestamp_ms"]) / 1000, tz=timezone.utc).strftime("%Y-%m") for row in rows if row.get("timestamp_ms")}
        for month in months:
            self.archive_movements_month(month)
        return {
            "seen": len(rows), "inserted": inserted,
            "deposits_raw_seen": deposit_result["raw_rows"],
            "withdrawals_raw_seen": withdrawal_result["raw_rows"],
            "deposits_pages": deposit_result["pages"],
            "withdrawals_pages": withdrawal_result["pages"],
            "deposits_state_counts": deposit_result["state_counts"],
            "withdrawals_state_counts": withdrawal_result["state_counts"],
            "deposits_in_window": deposit_result["in_window_rows"],
            "withdrawals_in_window": withdrawal_result["in_window_rows"],
            "deposits_unique": deposit_result["unique_rows"],
            "withdrawals_unique": withdrawal_result["unique_rows"],
            "deposits_eligible": eligible_deposits,
            "withdrawals_eligible": eligible_withdrawals,
            "window_start_ms": min(deposit_result["window_start_ms"], withdrawal_result["window_start_ms"]),
            "window_days": max(1, int(days_back)),
        }

    def sync_recent_fills(
        self, days_back: int = 90, *, max_pages: int = 100,
        max_total_pages: int = 500, max_duration_seconds: float = 300.0,
        max_orders_per_run: int = 100, progress_callback=None,
    ) -> dict:
        """Discover fills, persist a resumable order queue, and reconcile one bounded batch.

        Fill history is fetched once per cycle. Its rows are retained in SQLite by
        order, so per-order reconciliation needs only the authoritative order-detail
        request and can resume safely after a process restart.
        """
        if not 1 <= int(max_pages) <= 1000:
            raise ValueError("max_pages must be between 1 and 1000")
        if not 1 <= int(max_total_pages) <= 10000:
            raise ValueError("max_total_pages must be between 1 and 10000")
        if not 1 <= float(max_duration_seconds) <= 3600:
            raise ValueError("max_duration_seconds must be between 1 and 3600")
        if not 1 <= int(max_orders_per_run) <= 1000:
            raise ValueError("max_orders_per_run must be between 1 and 1000")
        started = time.monotonic()
        pages_fetched = 0
        fills_rows_fetched = 0
        start_ms = int((time.time() - max(1, days_back) * 86400) * 1000)
        end_ms = int(time.time() * 1000)

        def fetch_window(window_start: int, window_end: int, depth: int = 0) -> list[dict]:
            nonlocal pages_fetched, fills_rows_fetched
            after = None
            collected: list[dict] = []
            for _ in range(max_pages):
                if pages_fetched >= max_total_pages:
                    raise OKXError(f"OKX fills-history reached total page safety limit ({max_total_pages}); history remains incomplete")
                if time.monotonic() - started >= max_duration_seconds:
                    raise OKXError(f"OKX accounting sync exceeded total time safety limit ({int(max_duration_seconds)}s) during fills history")
                page = self.okx.get_fills_history_page(
                    after=after, begin=str(window_start), end=str(window_end), limit=100,
                )
                pages_fetched += 1
                batch = page.get("data") or []
                if not isinstance(batch, list):
                    raise OKXError("OKX fills-history returned invalid data")
                fills_rows_fetched += len(batch)
                collected.extend(row for row in batch if isinstance(row, dict))
                if progress_callback is not None:
                    progress_callback({"stage": "fills_history", "pages_fetched": pages_fetched,
                                       "fills_seen": fills_rows_fetched,
                                       "elapsed_seconds": round(time.monotonic() - started, 2)})
                if len(batch) < 100:
                    return collected
                next_after = str(batch[-1].get("billId") or "")
                if not next_after or next_after == after:
                    raise OKXError("OKX fills-history pagination did not advance; no incomplete page is treated as complete")
                after = next_after

            if window_end - window_start <= 1 or depth >= 32:
                raise OKXError("OKX fills-history exceeded pagination safety limit in the smallest time window")
            midpoint = (window_start + window_end) // 2
            return fetch_window(window_start, midpoint, depth + 1) + fetch_window(midpoint + 1, window_end, depth + 1)

        rows = fetch_window(start_ms, end_ms)
        grouped: dict[tuple[str, str], list[dict]] = {}
        seen_trade_ids: dict[tuple[str, str], set[str]] = {}
        for row in rows:
            instrument = str(row.get("instId") or "").upper()
            order_id = str(row.get("ordId") or "")
            if not instrument.endswith("-USDC") or not order_id:
                continue
            key = (instrument, order_id)
            trade_id = str(row.get("tradeId") or "")
            if trade_id and trade_id in seen_trade_ids.setdefault(key, set()):
                continue
            if trade_id:
                seen_trade_ids[key].add(trade_id)
            grouped.setdefault(key, []).append(row)

        self.store.enqueue_accounting_orders(grouped, int(time.time() * 1000))
        batch = self.store.list_accounting_orders(max_orders_per_run)
        reconciled = 0
        inserted = 0
        failures = []
        processed = 0
        for job in batch:
            if time.monotonic() - started >= max_duration_seconds:
                break
            instrument, order_id = job["instrument"], job["order_id"]
            processed += 1
            try:
                result = self.sync_order(instrument, order_id, raw_fills=job["fills"])
                if not result.get("complete", False):
                    raise OKXError(f"Order remains non-terminal or incomplete (state={result.get('status', 'unknown')})")
                self.store.mark_accounting_order_complete(instrument, order_id, int(time.time() * 1000))
                reconciled += 1
                inserted += int(result.get("fills_inserted", 0))
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                self.store.mark_accounting_order_failed(instrument, order_id, message, int(time.time() * 1000))
                failures.append({"instrument": instrument, "order_id": order_id, "error": message[:500]})
            if progress_callback is not None:
                summary = self.store.accounting_order_queue_summary()
                progress_callback({"stage": "order_reconciliation", "pages_fetched": pages_fetched,
                                   "fills_seen": fills_rows_fetched, "orders_processed": processed,
                                   "orders_reconciled": reconciled, "orders_pending": summary["pending"],
                                   "orders_failed": summary["failed"],
                                   "elapsed_seconds": round(time.monotonic() - started, 2)})

        queue = self.store.accounting_order_queue_summary()
        return {
            "fills_seen": len(rows), "orders_seen": queue["total"],
            "orders_reconciled": queue["completed"], "orders_processed_this_run": processed,
            "orders_pending": queue["pending"], "orders_failed": queue["failed"],
            "queue_failures": self.store.accounting_order_queue_failures(10),
            "fills_inserted": inserted, "pages_fetched": pages_fetched,
            "duration_seconds": round(time.monotonic() - started, 2),
            "complete": queue["pending"] == 0 and queue["failed"] == 0,
            "failures": failures[:20],
        }


    def _movement_csv(self, rows: list[dict]) -> str:
        fields = ["Date (UTC)", "Type", "Asset", "Amount", "Fee", "Fee Asset", "Movement ID",
                  "Transaction ID", "Status", "OKX Type", "Related ID", "Account Mode", "Source"]
        out = io.StringIO(newline="")
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            dt = datetime.fromtimestamp(int(row["timestamp_ms"]) / 1000, tz=timezone.utc)
            writer.writerow({
                "Date (UTC)": dt.strftime("%d.%m.%Y %H:%M:%S"), "Type": row["movement_type"],
                "Asset": row["asset"], "Amount": row["amount"], "Fee": row["fee"],
                "Fee Asset": row["fee_asset"], "Movement ID": row["movement_id"],
                "Transaction ID": row["transaction_id"], "Status": row["status"],
                "OKX Type": row["okx_type"], "Related ID": row["related_id"],
                "Account Mode": "DEMO", "Source": "OKX_ACCOUNT_HISTORY",
            })
        return "\ufeff" + out.getvalue()

    def archive_movements_month(self, month: str) -> str:
        start, end = self._month_bounds(month)
        rows = self.store.list_movements(start, end)
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"BOTKO_MOVEMENTS_{month}.csv"
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(self._movement_csv(rows), encoding="utf-8", newline="")
        os.replace(temp, path)
        return str(path)

    def export_movements_csv(self, month: str | None = None) -> str:
        if month:
            start, end = self._month_bounds(month)
            rows = self.store.list_movements(start, end)
        else:
            rows = self.store.list_movements()
        return self._movement_csv(rows)

    def list_movement_archives(self) -> list[dict]:
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        if not directory.exists():
            return []
        result = []
        for path in sorted(directory.glob("BOTKO_MOVEMENTS_20??-??.csv"), reverse=True):
            month = path.stem.removeprefix("BOTKO_MOVEMENTS_")
            try:
                self._month_bounds(month)
            except ValueError:
                continue
            if path.is_file():
                result.append({"month": month, "size_bytes": path.stat().st_size})
        return result

    def read_movement_archive(self, month: str) -> str:
        self._month_bounds(month)
        directory = Path(os.getenv("BOTKO_TAX_ARCHIVE_DIR", "./data/tax_archives"))
        path = directory / f"BOTKO_MOVEMENTS_{month}.csv"
        if not path.is_file():
            self.archive_movements_month(month)
        return path.read_text(encoding="utf-8")
