"""Guarded OKX DEMO SPOT order execution; no strategy or automatic signals."""
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import secrets
import time
import threading

from botko_engine.exchanges.okx_client import OKXError
from botko_engine.fee_policy import max_sellable_base, required_base_balance


def _d(value, field):
    try:
        out = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Neplatná hodnota {field}.")
    if not out.is_finite() or out <= 0:
        raise ValueError(f"{field} musí byť kladné konečné číslo.")
    return out


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("OKX vrátilo neplatný lotSz/tickSz.")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _order_is_fully_reconciled(accounting_result: dict) -> bool:
    """Require both fill reconciliation and a terminal OKX order state."""
    return (
        accounting_result.get("complete") is True
        and str(accounting_result.get("status") or "").lower()
        in {"filled", "canceled", "mmp_canceled"}
    )


class OrderOutcomeUnknown(OKXError):
    """POST outcome is uncertain; clOrdId must be reconciled before another order."""

    def __init__(self, client_order_id: str):
        self.client_order_id = client_order_id
        super().__init__(f"Výsledok POST nie je známy. NEOPAKUJ objednávku; najprv over clOrdId={client_order_id}.")


class OrderService:
    def __init__(self, okx_client, accounting_service, *, position_manager=None,
                 max_quote_per_order: Decimal = Decimal("100")):
        self.okx = okx_client
        self.accounting = accounting_service
        self.positions = position_manager
        self.store = getattr(accounting_service, "store", None)
        if self.store is None:
            raise ValueError("OrderService requires durable accounting storage for order intents")
        self.max_quote_per_order = Decimal(max_quote_per_order)
        if not self.max_quote_per_order.is_finite() or self.max_quote_per_order <= 0:
            raise ValueError("max_quote_per_order must be a positive finite amount")
        self._submission_lock = threading.Lock()
        self._last_submit_monotonic = 0.0

    def reconcile_by_client_id(self, *, instrument: str, client_order_id: str) -> dict:
        """Resolve an uncertain POST using OKX clOrdId lookup; never places a new order."""
        instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
        if not client_order_id or len(client_order_id) > 32:
            raise ValueError("Neplatný clOrdId.")
        intent = self.store.get_order_intent(client_order_id)
        if intent is None:
            raise ValueError("Neznámy clOrdId; reconciliation je povolená iba pre uložený DEMO order intent.")
        if intent["instrument"] != instrument or intent["account_mode"] != "DEMO" or intent["exchange"] != "OKX":
            raise ValueError("Order intent identity/account mismatch; reconciliation blocked.")
        if intent["status"] in {"RECONCILED", "REJECTED"}:
            return {"resolved": intent["status"] == "RECONCILED", "mode": "DEMO",
                    "instrument": instrument, "clOrdId": client_order_id,
                    "ordId": intent.get("order_id") or None, "intent_status": intent["status"],
                    "message": "Order intent is already terminal; no exchange POST is performed."}
        payload = self.okx.get_order_by_client_id(instrument, client_order_id)
        rows = payload.get("data") or []
        if len(rows) != 1:
            return {"resolved": False, "mode": "DEMO", "instrument": instrument,
                    "clOrdId": client_order_id, "message": "OKX zatiaľ nevrátilo jednoznačný order. Neodosielaj nový príkaz."}
        row = rows[0]
        if str(row.get("clOrdId") or "") != client_order_id:
            raise OKXError("OKX clOrdId does not match the persisted order intent")
        if str(row.get("instId") or "").upper() != instrument:
            raise OKXError("OKX instrument does not match the persisted order intent")
        order_id = str(row.get("ordId") or "")
        if not order_id:
            raise OKXError("OKX order detail nemá ordId; účtovníctvo ostáva neuzavreté.")
        self.store.update_order_intent(
            client_order_id, status="ACKNOWLEDGED_PENDING_ACCOUNTING",
            order_id=order_id, updated_at_ms=int(time.time() * 1000),
        )
        accounting = self.accounting.sync_order(instrument, order_id)
        final_status = "RECONCILED" if _order_is_fully_reconciled(accounting) else "ACKNOWLEDGED_PENDING_ACCOUNTING"
        self.store.update_order_intent(
            client_order_id, status=final_status, order_id=order_id,
            error="" if final_status == "RECONCILED" else "Accounting reconciliation is incomplete",
            updated_at_ms=int(time.time() * 1000),
        )
        return {"resolved": True, "mode": "DEMO", "instrument": instrument,
                "clOrdId": client_order_id, "ordId": order_id, "accounting": accounting,
                "intent_status": final_status}

    def reconcile_pending_intents(self) -> list[dict]:
        """Resolve every persisted ambiguous/prepared order without issuing new POSTs."""
        results = []
        for intent in self.store.list_unresolved_order_intents():
            try:
                result = self.reconcile_by_client_id(
                    instrument=intent["instrument"],
                    client_order_id=intent["client_order_id"],
                )
            except Exception as exc:
                result = {
                    "resolved": False, "mode": "DEMO",
                    "instrument": intent["instrument"],
                    "clOrdId": intent["client_order_id"],
                    "error": type(exc).__name__,
                }
            results.append(result)
        return results

    def submit_limit_ioc(self, *, instrument: str, side: str, size: str, price: str,
                         strategy_id: str | None = None, signal_candle_ts: str = "",
                         signal_id: str = "") -> dict:
        with self._submission_lock:
            if self.store.has_unresolved_order_intents():
                pending = self.store.list_unresolved_order_intents()
                pending_id = pending[0]["client_order_id"] if pending else "unknown"
                raise OrderOutcomeUnknown(pending_id)
            now = time.monotonic()
            if now - self._last_submit_monotonic < 2.0:
                raise ValueError("Bezpečnostná pauza: medzi manuálnymi DEMO objednávkami počkaj aspoň 2 sekundy.")
            self._last_submit_monotonic = now
            return self._submit_limit_ioc(
                instrument=instrument, side=side, size=size, price=price,
                strategy_id=strategy_id, signal_candle_ts=signal_candle_ts, signal_id=signal_id,
            )

    def _submit_limit_ioc(self, *, instrument: str, side: str, size: str, price: str,
                          strategy_id: str | None = None, signal_candle_ts: str = "",
                          signal_id: str = "") -> dict:
        instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
        if self.store.has_unresolved_order_intents():
            pending = self.store.list_unresolved_order_intents()
            pending_id = pending[0]["client_order_id"] if pending else "unknown"
            raise OrderOutcomeUnknown(pending_id)
        side = str(side or "").lower()
        if side not in {"buy", "sell"}:
            raise ValueError("Povolená strana je BUY alebo SELL.")
        requested_size, requested_price = _d(size, "size"), _d(price, "price")
        rules = self.okx.get_instrument_rules(instrument)
        lot = _d(rules.get("lotSz"), "lotSz")
        tick = _d(rules.get("tickSz"), "tickSz")
        minimum = _d(rules.get("minSz"), "minSz")
        normalized_size = _floor_step(requested_size, lot)
        normalized_price = _floor_step(requested_price, tick)
        if normalized_size < minimum:
            raise ValueError(f"Objem po zaokrúhlení je pod minSz {minimum}.")
        quote_value = normalized_size * normalized_price
        min_notional = Decimal(str(rules.get("minNotional") or "0"))
        if quote_value < min_notional:
            raise ValueError(f"Objem objednávky je pod minimálnou hodnotou {min_notional} USDC.")
        # The configured quote cap limits new BUY exposure. Applying it to
        # SELL could prevent a protective exit from reducing or closing a larger
        # position, so SELL remains bounded by confirmed inventory and balance.
        if side == "buy" and quote_value > self.max_quote_per_order:
            raise ValueError(f"BUY objednávka prekračuje DEMO limit {self.max_quote_per_order} USDC.")

        # Validate spendable funds before submitting. Reserve a small fee buffer for BUY.
        base, _quote = instrument.split("-", 1)
        currency = "USDC" if side == "buy" else base
        if side == "sell":
            if self.positions is None:
                raise RuntimeError("SELL is blocked: fill-ledger PositionManager is required")
            # Strategy orders may consume only their own fill-attributed
            # inventory. Manual orders continue to use the aggregate Botko ledger.
            position = (
                self.positions.get_strategy_position(strategy_id, instrument)
                if strategy_id else self.positions.get_position(instrument)
            )
            if strategy_id:
                aggregate_position = self.positions.get_position(instrument)
                if position.quantity > aggregate_position.quantity:
                    raise ValueError(
                        "SELL is blocked: strategy-attributed inventory exceeds aggregate confirmed "
                        "exchange inventory; reconcile manual/other-strategy SELL allocation first"
                    )
            # Reserve up to 1% of base inventory for a possible base-currency
            # execution fee. This deliberately leaves a small residual rather
            # than risking a negative ledger position on a full-size SELL.
            max_sell_size = max_sellable_base(position.quantity, lot)
            ownership = "strategy" if strategy_id else "Botko"
            if not position.is_open or normalized_size > max_sell_size:
                raise ValueError(
                    f"SELL exceeds fee-reserved {ownership} inventory: requested {normalized_size}, "
                    f"maximum {max_sell_size}, ledger quantity {position.quantity}"
                )
        balance = self.okx.get_balance(currency)
        rows = balance.get("data") or []
        details = rows[0].get("details", []) if rows and isinstance(rows[0], dict) else []
        detail = next((x for x in details if str(x.get("ccy") or "").upper() == currency), None)
        available = Decimal(str((detail or {}).get("availBal") or "0"))
        required = quote_value * Decimal("1.01") if side == "buy" else required_base_balance(normalized_size)
        if available < required:
            raise ValueError(f"Nedostatočný dostupný zostatok {currency}: {available}; potrebné približne {required}.")

        client_id = ("BKO" + secrets.token_hex(10).upper())[:32]
        now_ms = int(time.time() * 1000)
        # Commit the intent before POST. If the process crashes at any point after this
        # write, restart recovery will reconcile this clOrdId and will never blindly resend.
        self.store.create_order_intent({
            "client_order_id": client_id, "instrument": instrument, "side": side,
            "requested_size": _fmt(normalized_size), "limit_price": _fmt(normalized_price),
            "created_at_ms": now_ms,
            "source": "STRATEGY" if strategy_id else "MANUAL",
            "strategy_id": strategy_id or "",
            "signal_candle_ts": signal_candle_ts,
            "signal_id": signal_id,
        })
        try:
            ack = self.okx.place_limit_ioc_order(instrument, side, _fmt(normalized_size), _fmt(normalized_price), client_id)
        except Exception as exc:
            self.store.update_order_intent(
                client_id, status="UNKNOWN", error=type(exc).__name__,
                updated_at_ms=int(time.time() * 1000),
            )
            raise OrderOutcomeUnknown(client_id) from exc
        rows = ack.get("data") or []
        if str(ack.get("code")) != "0" or len(rows) != 1:
            reason = f"OKX nepotvrdilo objednávku: {ack.get('msg', 'neznáma chyba')}"
            self.store.update_order_intent(
                client_id, status="REJECTED", error=reason,
                updated_at_ms=int(time.time() * 1000),
            )
            raise OKXError(reason)
        row = rows[0]
        if str(row.get("sCode") or "0") != "0":
            reason = f"OKX odmietlo objednávku: {row.get('sMsg', row.get('sCode'))}"
            self.store.update_order_intent(
                client_id, status="REJECTED", error=reason,
                updated_at_ms=int(time.time() * 1000),
            )
            raise OKXError(reason)
        order_id = str(row.get("ordId") or "")
        if not order_id:
            self.store.update_order_intent(
                client_id, status="UNKNOWN", error="Acknowledgement did not include ordId",
                updated_at_ms=int(time.time() * 1000),
            )
            raise OrderOutcomeUnknown(client_id)

        self.store.update_order_intent(
            client_id, status="ACKNOWLEDGED_PENDING_ACCOUNTING", order_id=order_id,
            updated_at_ms=int(time.time() * 1000),
        )
        sync = None
        try:
            sync = self.accounting.sync_order(instrument, order_id)
        except Exception as exc:
            sync = {"complete": False, "error": type(exc).__name__}
        intent_status = "RECONCILED" if sync and _order_is_fully_reconciled(sync) else "ACKNOWLEDGED_PENDING_ACCOUNTING"
        self.store.update_order_intent(
            client_id, status=intent_status, order_id=order_id,
            error="" if intent_status == "RECONCILED" else str((sync or {}).get("error") or "Accounting pending"),
            updated_at_ms=int(time.time() * 1000),
        )
        return {
            "mode": "DEMO", "instrument": instrument, "side": side.upper(),
            "size": _fmt(normalized_size), "limit_price": _fmt(normalized_price),
            "estimated_quote": _fmt(quote_value), "clOrdId": client_id, "ordId": order_id,
            "acknowledged_at_ms": int(time.time() * 1000), "accounting": sync,
            "intent_status": intent_status,
            "message": "Objednávka odoslaná do OKX DEMO. Výsledok fillov sa overuje cez OKX.",
        }
