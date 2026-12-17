"""Guarded DEMO execution coordinator for strategy signals.

This module connects a signal evaluator to portfolio risk checks and the
existing durable OrderService. It never marks positions from acknowledgements:
the accounting fill ledger remains the source of truth.
"""
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import time

from botko_engine.risk import RiskManager


class ExecutionBlocked(RuntimeError):
    """A signal cannot be executed safely with the currently available evidence."""


def _positive(value, name: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ExecutionBlocked(f"Invalid {name}") from exc
    if not number.is_finite() or number <= 0:
        raise ExecutionBlocked(f"Invalid {name}")
    return number


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise ExecutionBlocked("Invalid OKX lotSz")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _fmt(value: Decimal) -> str:
    return format(value, "f")


class StrategyExecutionCoordinator:
    """Evaluate confirmed APEX signals and, only when explicitly enabled, submit DEMO orders."""

    STRATEGY_ID = "apex_612_rsi"

    def __init__(
        self, *, strategy, order_service, okx_client, position_manager,
        risk_manager: RiskManager, protection_service=None, exit_order_coordinator=None,
        stop_loss_pct=Decimal("2.55"), now_ms=None, max_ticker_age_ms: int = 10_000,
    ):
        if isinstance(max_ticker_age_ms, bool) or int(max_ticker_age_ms) <= 0:
            raise ValueError("max_ticker_age_ms must be positive")
        self.strategy = strategy
        self.orders = order_service
        self.okx = okx_client
        self.positions = position_manager
        self.risk = risk_manager
        self.protection = protection_service
        self.exit_orders = exit_order_coordinator
        self.stop_loss_pct = _positive(stop_loss_pct, "stop_loss_pct")
        if self.stop_loss_pct >= 100:
            raise ValueError("stop_loss_pct must be below 100")
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.max_ticker_age_ms = int(max_ticker_age_ms)

    def _fresh_price(self, instrument: str, side: str) -> Decimal:
        payload = self.okx.get_ticker(instrument)
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ExecutionBlocked("OKX ticker request failed")
        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ExecutionBlocked("OKX did not return exactly one ticker")
        row = rows[0]
        if str(row.get("instId") or "").upper() != instrument:
            raise ExecutionBlocked("OKX ticker instrument mismatch")
        price_field = "askPx" if side == "buy" else "bidPx"
        price = _positive(row.get(price_field), f"ticker {price_field}")
        raw_ts = row.get("ts")
        if isinstance(raw_ts, bool):
            raise ExecutionBlocked("Invalid OKX ticker timestamp")
        try:
            timestamp = int(str(raw_ts))
        except (TypeError, ValueError) as exc:
            raise ExecutionBlocked("Invalid OKX ticker timestamp") from exc
        if timestamp <= 0 or str(timestamp) != str(raw_ts):
            raise ExecutionBlocked("Invalid OKX ticker timestamp")
        now = self.now_ms()
        if isinstance(now, bool) or not isinstance(now, int) or now <= 0:
            raise ExecutionBlocked("Invalid local clock")
        age = now - timestamp
        if age < -5_000 or age > self.max_ticker_age_ms:
            raise ExecutionBlocked("OKX ticker is stale or future-dated")
        return price

    @staticmethod
    def _balance_detail(payload: dict, currency: str) -> dict:
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ExecutionBlocked(f"OKX {currency} balance request failed")
        rows = payload.get("data")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise ExecutionBlocked(f"OKX {currency} balance response is invalid")
        details = rows[0].get("details")
        if not isinstance(details, list):
            raise ExecutionBlocked(f"OKX {currency} balance details are missing")
        detail = next((x for x in details if isinstance(x, dict)
                       and str(x.get("ccy") or "").upper() == currency), None)
        if detail is None:
            raise ExecutionBlocked(f"OKX {currency} balance is unavailable")
        return detail

    def _portfolio_snapshot(self, instrument: str) -> tuple[Decimal, Decimal, int, Decimal, Decimal]:
        """Return available USDC, equity, open count, total exposure and this-pair exposure.

        All Botko fill-ledger positions are marked using fresh OKX bids. If any
        open position cannot be marked reliably, a new BUY is blocked.
        """
        balance = self._balance_detail(self.okx.get_balance("USDC"), "USDC")
        try:
            available = Decimal(str(balance.get("availBal") or "0"))
            cash = Decimal(str(balance.get("cashBal") or "0"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ExecutionBlocked("Invalid USDC balance values") from exc
        if not available.is_finite() or available < 0 or not cash.is_finite() or cash < 0:
            raise ExecutionBlocked("Invalid USDC balance values")
        positions = [p for p in self.positions.get_positions() if p.is_open]
        exposure = Decimal("0")
        pair_exposure = Decimal("0")
        for position in positions:
            mark = self._fresh_price(position.instrument, "sell")
            marked_value = position.quantity * mark
            exposure += marked_value
            if position.instrument == instrument:
                pair_exposure = marked_value
        equity = cash + exposure
        if equity <= 0:
            raise ExecutionBlocked("USDC equity cannot be established from cash and confirmed Botko positions")
        return available, equity, len(positions), exposure, pair_exposure

    def _initial_candle_payload(self, instrument: str, timeframe: str):
        if self.protection is None or not self.protection.exits.settings.candle_sl_enabled:
            return None
        try:
            return self.okx.get_candles(instrument, timeframe, 50)
        except Exception:
            # The APEX source falls back to percentage SL when wick history is unavailable.
            return None

    def _submit_buy(self, instrument: str, signal: dict) -> dict:
        signal_ts = str(signal.get("signal_candle_ts") or "")
        if not signal_ts.isdigit() or int(signal_ts) <= 0:
            raise ExecutionBlocked("BUY signal has no valid confirmed candle timestamp")
        if signal.get("signal_candle_confirmed") is not True:
            raise ExecutionBlocked("BUY signal candle is not confirmed")
        if signal.get("buy") is not True:
            raise ExecutionBlocked("Strategy did not authorize BUY")
        if self.protection is None or self.exit_orders is None:
            raise ExecutionBlocked("Position protection and exit coordinator are required before BUY")
        price = self._fresh_price(instrument, "buy")
        candle_payload = self._initial_candle_payload(instrument, "15m")
        candle_type = getattr(getattr(self.strategy, "settings", None), "candle_type", "normal")
        exit_settings = self.protection.exits.settings
        initial_stop = self.protection.exits.initial_stop_price(
            entry_price=price, candle_payload=candle_payload,
            entry_timestamp_ms=self.now_ms(), candle_type=candle_type,
        )
        if exit_settings.stop_loss_enabled:
            percent_stop = price * (
                Decimal("1") - exit_settings.stop_loss_pct / Decimal("100")
            )
            initial_stop = min(initial_stop, percent_stop) if initial_stop > 0 else percent_stop
        if initial_stop <= 0 or initial_stop >= price:
            raise ExecutionBlocked("No valid initial protective stop is available; BUY blocked")
        rules = self.okx.get_instrument_rules(instrument)
        lot = _positive(rules.get("lotSz"), "lotSz")
        minimum = _positive(rules.get("minSz"), "minSz")
        min_notional = Decimal(str(rules.get("minNotional") or "0"))
        if not min_notional.is_finite() or min_notional < 0:
            raise ExecutionBlocked("Invalid OKX minNotional")
        available, equity, open_count, exposure, current = self._portfolio_snapshot(instrument)
        decision = self.risk.assess_buy(
            instrument=instrument, available_usdc=available, equity_usdc=equity,
            entry_price=price, stop_price=initial_stop, current_position_usdc=current,
            total_exposure_usdc=exposure, open_positions=open_count,
            lot_size=lot, min_size=minimum, min_notional_usdc=min_notional,
        )
        if not decision.approved:
            raise ExecutionBlocked(decision.reason)
        # One durable BUY intent per instrument and confirmed candle, regardless of zone.
        signal_id = f"{self.STRATEGY_ID}:{instrument}:BUY:{signal_ts}"
        submitted = self.orders.submit_limit_ioc(
            instrument=instrument, side="buy", size=_fmt(decision.quantity),
            price=_fmt(price), strategy_id=self.STRATEGY_ID,
            signal_candle_ts=signal_ts, signal_id=signal_id,
        )
        # When accounting already confirms a fill, persist the initial stop
        # immediately in this same execution pass rather than waiting for the
        # periodic protection loop. Pending accounting is recovered by that loop.
        if submitted.get("intent_status") == "RECONCILED" and self.protection is not None:
            opened = self.positions.get_strategy_position(self.STRATEGY_ID, instrument)
            if opened.is_open:
                entry_ts = self.positions.get_strategy_position_entry_timestamp_ms(
                    self.STRATEGY_ID, instrument,
                )
                if entry_ts is None:
                    submitted["protection_error"] = "Confirmed BUY has no opening fill timestamp"
                else:
                    state = self.protection.store.get_exit_state(self.STRATEGY_ID, instrument)
                    protected = (
                        self.protection.reconcile(instrument, strategy_id=self.STRATEGY_ID)
                        if state is not None else
                        self.protection.initialize_for_position(
                            instrument, strategy_id=self.STRATEGY_ID,
                            entry_timestamp_ms=entry_ts, interval_ms=900_000,
                            updated_at_ms=self.now_ms(),
                            candle_payload=candle_payload,
                            candle_type=candle_type,
                        )
                    )
                    submitted["protection_status"] = protected.status
                    if protected.status not in {"RESTORED", "EXIT_SIGNAL_PENDING"}:
                        submitted["protection_error"] = protected.reason
        return submitted

    def _submit_sell(self, instrument: str, signal: dict) -> dict:
        signal_ts = str(signal.get("signal_candle_ts") or "")
        if not signal_ts.isdigit() or int(signal_ts) <= 0:
            raise ExecutionBlocked("SELL signal has no valid confirmed candle timestamp")
        if signal.get("signal_candle_confirmed") is not True:
            raise ExecutionBlocked("SELL signal candle is not confirmed")
        if signal.get("sell") is not True:
            raise ExecutionBlocked("Strategy did not authorize SELL")
        position = self.positions.get_strategy_position(self.STRATEGY_ID, instrument)
        if not position.is_open or position.quantity <= 0:
            raise ExecutionBlocked("No confirmed strategy-owned inventory to SELL")
        if self.protection is None or self.exit_orders is None:
            raise ExecutionBlocked("Persisted exit protection/coordinator is required for RSI SELL")

        # Every RSI SELL becomes a durable pending exit. It remains active
        # across later candles and restarts until confirmed fills flatten it.
        state = self.protection.store.get_exit_state(self.STRATEGY_ID, instrument)
        if state is None:
            entry_ts = self.positions.get_strategy_position_entry_timestamp_ms(
                self.STRATEGY_ID, instrument,
            )
            if entry_ts is None:
                raise ExecutionBlocked("Open strategy position has no confirmed opening fill timestamp")
            initialized = self.protection.initialize_for_position(
                instrument, strategy_id=self.STRATEGY_ID,
                entry_timestamp_ms=entry_ts, interval_ms=900_000,
                updated_at_ms=self.now_ms(),
                candle_payload=self._initial_candle_payload(instrument, "15m"),
                candle_type=getattr(getattr(self.strategy, "settings", None), "candle_type", "normal"),
            )
            if initialized.status not in {"RESTORED", "EXIT_SIGNAL_PENDING"}:
                raise ExecutionBlocked("Initial protective stop could not be persisted")
        pending = self.protection.mark_exit_pending(
            instrument, strategy_id=self.STRATEGY_ID,
            signal_candle_ts=int(signal_ts),
            reason=str(signal.get("sell_reason") or "APEX RSI SELL"),
            updated_at_ms=self.now_ms(),
        )
        if pending.status != "EXIT_SIGNAL_PENDING":
            raise ExecutionBlocked(
                f"RSI SELL could not become a persisted pending exit: {pending.status}"
            )
        result = self.exit_orders.execute_pending_exit(
            instrument=instrument, strategy_id=self.STRATEGY_ID,
        )
        if result.status in {"BLOCKED", "NOT_READY", "FLAT", "DUST_REMAINS"}:
            raise ExecutionBlocked(result.reason)
        return {
            "mode": "DEMO",
            "instrument": instrument,
            "side": "SELL",
            "status": result.status,
            "reason": result.reason,
            "requested_size": str(result.requested_size),
            "remaining_position": str(result.remaining_position),
            "order": result.order_result,
        }

    def run_once(self, instruments, *, timeframe="15m", execution_enabled=False) -> list[dict]:
        """Evaluate one scan pass. execution_enabled must be an explicit caller decision."""
        results = []
        normalized = sorted({str(pair or "").strip().upper() for pair in instruments if pair})
        for instrument in normalized:
            try:
                instrument = self.okx.require_account_allowed_usdc_spot_pair(instrument)
                self.strategy.refresh_runtime_state(instrument)
                positions = self.positions.get_strategy_positions(self.STRATEGY_ID)
                self.strategy.active_positions = {
                    position.base_currency for position in positions if position.is_open
                }
                signal = self.strategy.evaluate(instrument, timeframe)
                row = {"instrument": instrument, "signal": signal, "action": "MONITOR_ONLY"}
                if execution_enabled and signal.get("signal_candle_confirmed") is True:
                    if signal.get("buy") is True:
                        row["order"] = self._submit_buy(instrument, signal)
                        if row["order"].get("protection_error"):
                            row["action"] = "BUY_SUBMITTED_UNPROTECTED"
                            row["error"] = row["order"]["protection_error"]
                        else:
                            row["action"] = "BUY_SUBMITTED"
                    elif signal.get("sell") is True:
                        row["order"] = self._submit_sell(instrument, signal)
                        if row["order"].get("status") == "RETRY_LIMIT_REACHED":
                            row["action"] = "SELL_RETRY_LIMIT"
                            row["error"] = row["order"].get("reason")
                        else:
                            row["action"] = "SELL_PENDING"
                    else:
                        row["action"] = "NO_ORDER"
                elif execution_enabled:
                    row["action"] = "BLOCKED_UNCONFIRMED_SIGNAL"
                results.append(row)
            except Exception as exc:
                results.append({
                    "instrument": instrument,
                    "action": "BLOCKED",
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return results
