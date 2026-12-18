"""Guarded OKX DEMO SPOT order execution.

Manual dashboard orders use the BKO clOrdId prefix; the DEMO auto-trader uses
BKS so strategy-owned positions can be rebuilt from the fill ledger.
"""
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import secrets
import time
import threading

from botko_engine.exchanges.okx_client import OKXError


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


# OKX: "Order does not exist".
OKX_ORDER_NOT_FOUND = "51603"
# An intent without ordId is treated as never accepted only when OKX reports
# it missing well after the POST deadline (OKX rejects requests past expTime).
MISSING_ORDER_GRACE_MS = 120_000
ALLOWED_CLIENT_ID_PREFIXES = {"BKO", "BKS"}


class OrderOutcomeUnknown(OKXError):
    """POST outcome is uncertain; clOrdId must be reconciled before another order."""

    def __init__(self, client_order_id: str):
        self.client_order_id = client_order_id
        super().__init__(f"Výsledok POST nie je známy. NEOPAKUJ objednávku; najprv over clOrdId={client_order_id}.")


class OrderService:
    def __init__(self, okx_client, accounting_service, *, max_quote_per_order: Decimal = Decimal("100"), state_store=None,
                 dust_value_usdc: Decimal = Decimal("1")):
        self.okx = okx_client
        self.dust_value_usdc = Decimal(dust_value_usdc)
        if not self.dust_value_usdc.is_finite() or self.dust_value_usdc < 0:
            raise ValueError("dust_value_usdc must be a finite non-negative amount")
        self.accounting = accounting_service
        self.state_store = state_store
        self.max_quote_per_order = Decimal(max_quote_per_order)
        if not self.max_quote_per_order.is_finite() or self.max_quote_per_order <= 0:
            raise ValueError("max_quote_per_order must be a positive finite amount")
        self._submission_lock = threading.Lock()
        # Serializes startup recovery and manual reconciliation of the same clOrdId.
        self._reconcile_lock = threading.RLock()
        self._last_submit_monotonic = 0.0
        self._pending_client_order_id: str | None = None

    def reconcile_by_client_id(self, *, instrument: str, client_order_id: str) -> dict:
        """Serialize all reconciliation paths for an order intent."""
        with self._reconcile_lock:
            return self._reconcile_by_client_id(instrument=instrument, client_order_id=client_order_id)

    def _reconcile_by_client_id(self, *, instrument: str, client_order_id: str) -> dict:
        """Resolve an uncertain POST using OKX clOrdId lookup; never places a new order."""
        instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
        if not client_order_id or len(client_order_id) > 32:
            raise ValueError("Neplatný clOrdId.")
        try:
            payload = self.okx.get_order_by_client_id(instrument, client_order_id)
        except OKXError as exc:
            if getattr(exc, "code", None) == OKX_ORDER_NOT_FOUND:
                return self._resolve_missing_order(instrument, client_order_id)
            raise
        rows = payload.get("data") or []
        if not rows:
            return self._resolve_missing_order(instrument, client_order_id)
        if len(rows) != 1:
            return {"resolved": False, "mode": "DEMO", "instrument": instrument,
                    "clOrdId": client_order_id, "message": "OKX zatiaľ nevrátilo jednoznačný order. Neodosielaj nový príkaz."}
        row = rows[0]
        if str(row.get("instId") or instrument).upper() != instrument or str(row.get("clOrdId") or client_order_id) != client_order_id:
            raise OKXError("OKX vrátilo order s odlišným instrumentom alebo clOrdId.")
        order_id = str(row.get("ordId") or "")
        if not order_id:
            raise OKXError("OKX order detail nemá ordId; účtovníctvo ostáva neuzavreté.")
        accounting = self.accounting.sync_order(instrument, order_id)
        complete = bool(accounting.get("complete"))
        if self.state_store is not None and self.state_store.get_order_intent(client_order_id):
            self.state_store.update_order_intent(client_order_id, status="RESOLVED" if complete else "UNKNOWN",
                                                 order_id=order_id, updated_at_ms=int(time.time() * 1000))
        if complete and self._pending_client_order_id == client_order_id:
            self._pending_client_order_id = None
        return {"resolved": complete, "mode": "DEMO", "instrument": instrument,
                "clOrdId": client_order_id, "ordId": order_id, "accounting": accounting,
                "message": "Objednávka a účtovníctvo zosúladené." if complete else "Účtovníctvo ešte nie je úplné; ďalšie objednávky ostávajú zablokované."}

    def _resolve_missing_order(self, instrument: str, client_order_id: str) -> dict:
        """Close an intent whose order OKX reports as non-existent, after the grace period.

        Without this an order that was never accepted (connection refused,
        crash between persisting the intent and POST) would block all trading
        forever. An intent that already received an ordId is never closed here.
        """
        intent = self.state_store.get_order_intent(client_order_id) if self.state_store is not None else None
        now_ms = int(time.time() * 1000)
        if (intent and not str(intent.get("order_id") or "")
                and intent.get("status") in {"PENDING", "UNKNOWN"}
                and now_ms - int(intent.get("created_at_ms") or now_ms) >= MISSING_ORDER_GRACE_MS):
            self._mark_order_intent(client_order_id, "REJECTED", error_code="NOT_FOUND")
            return {"resolved": True, "rejected": True, "mode": "DEMO", "instrument": instrument,
                    "clOrdId": client_order_id,
                    "message": "OKX order neexistuje ani po bezpečnostnej lehote; zámer uzavretý ako neodoslaný."}
        return {"resolved": False, "mode": "DEMO", "instrument": instrument, "clOrdId": client_order_id,
                "message": "OKX order zatiaľ nenašlo. Neodosielaj nový príkaz; kontrola sa zopakuje."}

    def reconcile_pending_order(self) -> dict | None:
        """Automatically reconcile the oldest persisted uncertain order; never submits an order."""
        if self.state_store is None:
            return None
        with self._reconcile_lock:
            pending = self.state_store.get_unresolved_order_intent()
            if not pending:
                return None
            return self.reconcile_by_client_id(
                instrument=str(pending["instrument"]),
                client_order_id=str(pending["client_order_id"]),
            )

    def submit_limit_ioc(self, *, instrument: str, side: str, size: str, price: str,
                         client_id_prefix: str = "BKO") -> dict:
        if client_id_prefix not in ALLOWED_CLIENT_ID_PREFIXES:
            raise ValueError("Neplatný prefix clOrdId.")
        with self._submission_lock:
            unresolved = self.state_store.get_unresolved_order_intent() if self.state_store is not None else None
            pending_id = (unresolved or {}).get("client_order_id") or self._pending_client_order_id
            if pending_id:
                raise ValueError(f"Existuje nevyjasnený DEMO príkaz clOrdId={pending_id}. Pred ďalšou objednávkou ho najprv zosúlaď s OKX.")
            now = time.monotonic()
            if now - self._last_submit_monotonic < 2.0:
                raise ValueError("Bezpečnostná pauza: medzi manuálnymi DEMO objednávkami počkaj aspoň 2 sekundy.")
            return self._submit_limit_ioc(instrument=instrument, side=side, size=size, price=price,
                                          client_id_prefix=client_id_prefix)

    def submission_pause_remaining(self) -> float:
        """Seconds until the global 2-second pause between submissions has elapsed."""
        return max(0.0, 2.0 - (time.monotonic() - self._last_submit_monotonic))

    def _mark_order_intent(self, client_order_id: str, status: str, *, order_id: str = "", error_code: str = "") -> None:
        if status in {"PENDING", "UNKNOWN"}:
            self._pending_client_order_id = client_order_id
        elif self._pending_client_order_id == client_order_id:
            self._pending_client_order_id = None
        if self.state_store is not None:
            self.state_store.update_order_intent(client_order_id, status=status, order_id=order_id,
                                                 error_code=error_code, updated_at_ms=int(time.time() * 1000))
    def _validate_portfolio_risk(self, instrument: str, proposed_quote: Decimal) -> None:
        """Fail closed on Botko-owned open exposure before adding another BUY."""
        if self.state_store is None:
            raise ValueError("Persistentné úložisko rizikových limitov nie je dostupné; BUY je zablokovaný.")
        settings = self.state_store.get_engine_settings()
        required = (
            "capital_usdc", "max_order_usdc", "max_position_usdc",
            "max_exposure_usdc", "max_open_positions",
        )
        if any(key not in settings for key in required):
            raise ValueError("Rizikové limity nie sú kompletne uložené; nová BUY objednávka je zablokovaná.")
        try:
            capital = _d(settings["capital_usdc"], "capital_usdc")
            max_order = _d(settings["max_order_usdc"], "max_order_usdc")
            max_position = _d(settings["max_position_usdc"], "max_position_usdc")
            max_exposure = _d(settings["max_exposure_usdc"], "max_exposure_usdc")
            max_open_positions = int(settings["max_open_positions"])
        except (ValueError, TypeError) as exc:
            raise ValueError("Uložené portfóliové limity nie sú platné.") from exc
        if (
            not 1 <= max_open_positions <= 50
            or max_order > max_position
            or max_position > max_exposure
            or max_exposure > capital
        ):
            raise ValueError("Uložené portfóliové limity porušujú bezpečnostné vzťahy.")

        quantities = self.state_store.list_botko_position_balances()
        position_values: dict[str, Decimal] = {}
        market_prices: dict[str, Decimal] = {}
        for pair, quantity_text in quantities.items():
            quantity = _d(quantity_text, "net_base_qty")
            ticker = self.okx.get_ticker(pair)
            rows = ticker.get("data") or []
            if len(rows) != 1 or str(rows[0].get("instId") or "").upper() != pair:
                raise ValueError(f"Nie je možné overiť aktuálnu cenu otvorenej pozície {pair}; BUY je zablokovaný.")
            last_price = _d(rows[0].get("last"), f"{pair}.last")
            market_prices[pair] = last_price
            position_values[pair] = quantity * last_price

        current_total = sum(position_values.values(), Decimal("0"))
        current_position = position_values.get(instrument, Decimal("0"))
        # Untradeable leftovers (below the dust value) are still counted in
        # exposure, but must not occupy an open-position slot forever.
        counted_positions = {pair for pair, value in position_values.items() if value >= self.dust_value_usdc}
        if current_position + proposed_quote > max_position:
            raise ValueError(
                f"BUY prekročí limit jednej pozície {max_position} USDC "
                f"(aktuálne {current_position}, nová objednávka {proposed_quote})."
            )
        if instrument not in counted_positions and len(counted_positions) >= max_open_positions:
            raise ValueError(f"Dosiahnutý maximálny počet otvorených pozícií: {max_open_positions}.")
        if current_total + proposed_quote > max_exposure:
            raise ValueError(
                f"BUY prekročí celkovú expozíciu {max_exposure} USDC "
                f"(aktuálne {current_total}, nová objednávka {proposed_quote})."
            )
        if current_total + proposed_quote > capital:
            raise ValueError("BUY by prekročil pridelený kapitál Botka.")

        # Include the requested pair even when currently flat, after the cheap
        # portfolio guards have had a chance to reject the order.
        if instrument not in market_prices:
            ticker = self.okx.get_ticker(instrument)
            rows = ticker.get("data") or []
            if len(rows) != 1 or str(rows[0].get("instId") or "").upper() != instrument:
                raise ValueError(f"Nie je možné overiť aktuálnu cenu {instrument}; BUY je zablokovaný.")
            market_prices[instrument] = _d(rows[0].get("last"), f"{instrument}.last")
        return {
            "market_prices": {pair: _fmt(price) for pair, price in market_prices.items()},
        }

    def _submit_limit_ioc(self, *, instrument: str, side: str, size: str, price: str,
                          client_id_prefix: str = "BKO") -> dict:
        if self.state_store is not None:
            saved_limits = self.state_store.get_engine_settings()
            if saved_limits.get("max_order_usdc"):
                try:
                    configured_limit = Decimal(saved_limits["max_order_usdc"])
                except Exception as exc:
                    raise ValueError("Uložený limit objednávky nie je platné číslo.") from exc
                if not configured_limit.is_finite() or configured_limit <= 0:
                    raise ValueError("Uložený limit objednávky musí byť kladné konečné číslo.")
                self.max_quote_per_order = configured_limit
        instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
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
        if quote_value > self.max_quote_per_order:
            raise ValueError(f"Objednávka prekračuje DEMO limit {self.max_quote_per_order} USDC.")
        risk_snapshot = None
        if side == "buy":
            risk_snapshot = self._validate_portfolio_risk(instrument, quote_value)

        # Validate spendable funds before submitting. Reserve a small fee buffer for BUY.
        base, _quote = instrument.split("-", 1)
        currency = "USDC" if side == "buy" else base
        balance = self.okx.get_balance(currency)
        rows = balance.get("data") or []
        details = rows[0].get("details", []) if rows and isinstance(rows[0], dict) else []
        detail = next((x for x in details if str(x.get("ccy") or "").upper() == currency), None)
        available = Decimal(str((detail or {}).get("availBal") or "0"))
        required = quote_value * Decimal("1.01") if side == "buy" else normalized_size
        if available < required:
            raise ValueError(f"Nedostatočný dostupný zostatok {currency}: {available}; potrebné približne {required}.")

        client_id = (client_id_prefix + secrets.token_hex(10).upper())[:32]
        created_at_ms = int(time.time() * 1000)
        if self.state_store is not None:
            if side == "buy":
                if risk_snapshot is None:
                    raise ValueError("BUY risk snapshot is missing; order is blocked.")
                self.state_store.create_buy_order_intent_with_reservation(
                    client_order_id=client_id, instrument=instrument,
                    quote_amount=_fmt(quote_value),
                    market_prices=risk_snapshot["market_prices"],
                    created_at_ms=created_at_ms,
                    dust_value_usdc=_fmt(self.dust_value_usdc),
                )
            else:
                self.state_store.create_order_intent(
                    client_order_id=client_id, instrument=instrument, side=side,
                    created_at_ms=created_at_ms,
                )
        self._last_submit_monotonic = time.monotonic()
        # POST is intentionally never retried. Ambiguous outcomes persist and block later orders.
        try:
            ack = self.okx.place_limit_ioc_order(instrument, side, _fmt(normalized_size), _fmt(normalized_price), client_id)
        except OKXError as exc:
            if getattr(exc, "code", None) is not None:
                # OKX answered with an application error: the order was not accepted.
                self._mark_order_intent(client_id, "REJECTED", error_code=str(exc.code))
                raise
            self._mark_order_intent(client_id, "UNKNOWN")
            raise OrderOutcomeUnknown(client_id) from exc
        except Exception as exc:
            self._mark_order_intent(client_id, "UNKNOWN")
            raise OrderOutcomeUnknown(client_id) from exc
        if str(ack.get("code", "0")) != "0":
            self._mark_order_intent(client_id, "REJECTED", error_code=str(ack.get("code") or ""))
            raise OKXError(f"OKX nepotvrdilo objednávku: {ack.get('msg', 'neznáma chyba')}")
        rows = ack.get("data") or []
        if len(rows) != 1:
            self._mark_order_intent(client_id, "UNKNOWN")
            raise OrderOutcomeUnknown(client_id)
        row = rows[0]
        if str(row.get("sCode") or "0") != "0":
            self._mark_order_intent(client_id, "REJECTED", error_code=str(row.get("sCode") or ""))
            raise OKXError(f"OKX odmietlo objednávku: {row.get('sMsg', row.get('sCode'))}")
        order_id = str(row.get("ordId") or "")
        if not order_id:
            self._mark_order_intent(client_id, "UNKNOWN")
            raise OrderOutcomeUnknown(client_id)
        self._mark_order_intent(client_id, "UNKNOWN", order_id=order_id)

        sync = None
        try:
            sync = self.accounting.sync_order(instrument, order_id)
        except Exception as exc:
            sync = {"complete": False, "error": type(exc).__name__}
        if sync.get("complete"):
            self._mark_order_intent(client_id, "RESOLVED", order_id=order_id)
        return {
            "mode": "DEMO", "instrument": instrument, "side": side.upper(),
            "size": _fmt(normalized_size), "limit_price": _fmt(normalized_price),
            "estimated_quote": _fmt(quote_value), "clOrdId": client_id, "ordId": order_id,
            "acknowledged_at_ms": int(time.time() * 1000), "accounting": sync,
            "message": "Objednávka odoslaná do OKX DEMO. Výsledok fillov sa overuje cez OKX.",
        }
