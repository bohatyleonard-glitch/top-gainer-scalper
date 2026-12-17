"""Single-step coordinator for already-triggered protective exits.

Execution prices are fetched from OKX immediately before submission. The
coordinator rejects missing, mismatched, malformed, future-dated, or stale
tickers and never accepts a caller-supplied execution price.
"""
from dataclasses import dataclass, replace
import hashlib
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import time
import threading

from botko_engine.fee_policy import max_sellable_base
from botko_engine.exit_manager import ExitState


def _positive_decimal(value, name: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Invalid {name}")
    return number


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise ValueError("Invalid OKX lotSz")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


@dataclass(frozen=True)
class ExitOrderResult:
    instrument: str
    status: str
    reason: str
    requested_size: Decimal = Decimal("0")
    remaining_position: Decimal = Decimal("0")
    order_result: dict | None = None


class ExitOrderCoordinator:
    """Submit one fee-reserved IOC SELL for a persisted protective exit."""

    def __init__(
        self, *, protection_service, order_service, now_ms=None,
        max_ticker_age_ms: int = 10_000, max_future_skew_ms: int = 5_000,
        max_exit_attempts: int = 5, retry_interval_ms: int = 15_000,
    ):
        if isinstance(max_ticker_age_ms, bool) or max_ticker_age_ms <= 0:
            raise ValueError("max_ticker_age_ms must be positive")
        if isinstance(max_future_skew_ms, bool) or max_future_skew_ms < 0:
            raise ValueError("max_future_skew_ms cannot be negative")
        if isinstance(max_exit_attempts, bool) or max_exit_attempts < 1:
            raise ValueError("max_exit_attempts must be positive")
        if isinstance(retry_interval_ms, bool) or retry_interval_ms < 0:
            raise ValueError("retry_interval_ms cannot be negative")
        self.protection = protection_service
        self.orders = order_service
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.max_ticker_age_ms = int(max_ticker_age_ms)
        self.max_future_skew_ms = int(max_future_skew_ms)
        self.max_exit_attempts = int(max_exit_attempts)
        self.retry_interval_ms = int(retry_interval_ms)
        # The strategy loop and protection loop can discover the same pending
        # exit concurrently. Serialize the full read/check/attempt/POST sequence.
        self._execution_lock = threading.Lock()

    def _fresh_okx_price(self, instrument: str) -> Decimal:
        payload = self.orders.okx.get_ticker(instrument)
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ValueError("OKX ticker request failed; protective SELL blocked")
        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError("OKX did not return exactly one ticker; protective SELL blocked")
        row = rows[0]
        if str(row.get("instId") or "").upper() != instrument:
            raise ValueError("OKX ticker instrument mismatch; protective SELL blocked")
        price = _positive_decimal(row.get("bidPx"), "OKX ticker best bid price")
        raw_ts = row.get("ts")
        if isinstance(raw_ts, bool):
            raise ValueError("Invalid OKX ticker timestamp")
        try:
            timestamp_ms = int(str(raw_ts))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid OKX ticker timestamp") from exc
        if timestamp_ms <= 0 or str(timestamp_ms) != str(raw_ts):
            raise ValueError("Invalid OKX ticker timestamp")
        now = self.now_ms()
        if isinstance(now, bool) or not isinstance(now, int) or now <= 0:
            raise ValueError("Invalid local clock for OKX ticker validation")
        age_ms = now - timestamp_ms
        if age_ms < -self.max_future_skew_ms:
            raise ValueError("OKX ticker timestamp is in the future; protective SELL blocked")
        if age_ms > self.max_ticker_age_ms:
            raise ValueError("OKX ticker is stale; protective SELL blocked")
        return price

    def execute_pending_exit(self, *, instrument: str, strategy_id: str | None = None) -> ExitOrderResult:
        with self._execution_lock:
            return self._execute_pending_exit(instrument=instrument, strategy_id=strategy_id)

    def _execute_pending_exit(self, *, instrument: str, strategy_id: str | None = None) -> ExitOrderResult:
        pair = str(instrument or "").strip().upper()
        if pair.count("-") != 1 or not pair.endswith("-USDC"):
            raise ValueError("Exit coordinator accepts only USDC-quoted SPOT instruments")

        protection = self.protection.reconcile(pair, strategy_id=strategy_id) if strategy_id else self.protection.reconcile(pair)
        position = protection.position
        if position is None:
            return ExitOrderResult(pair, "BLOCKED", "Position reconciliation returned no inventory snapshot")
        if not position.is_open or position.quantity <= 0:
            return ExitOrderResult(pair, "FLAT", "No confirmed Botko inventory remains")
        if protection.status != "EXIT_SIGNAL_PENDING":
            return ExitOrderResult(
                pair, "NOT_READY",
                "A persisted protective exit signal is required before submitting a SELL",
                remaining_position=position.quantity,
            )

        unresolved = self.orders.store.list_unresolved_order_intents()
        if unresolved:
            return ExitOrderResult(
                pair, "WAIT_RECONCILIATION",
                "An earlier order intent is unresolved; reconcile it before any further SELL",
                remaining_position=position.quantity,
            )

        # Price source is the OKX ticker only; no external/caller-provided price is trusted.
        execution_price = self._fresh_okx_price(pair)
        rules = self.orders.okx.get_instrument_rules(pair)
        lot = _positive_decimal(rules.get("lotSz"), "lotSz")
        minimum = _positive_decimal(rules.get("minSz"), "minSz")
        try:
            min_notional = Decimal(str(rules.get("minNotional") or "0"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("Invalid minNotional") from exc
        if not min_notional.is_finite() or min_notional < 0:
            raise ValueError("Invalid minNotional")

        # Keep the same conservative 1% base-fee reserve enforced by OrderService.
        fee_reserved_size = max_sellable_base(position.quantity, lot)
        cap_size = _floor_step(self.orders.max_quote_per_order / execution_price, lot)
        requested_size = min(fee_reserved_size, cap_size)
        if requested_size < minimum:
            return ExitOrderResult(
                pair, "DUST_REMAINS",
                "Remaining inventory is below OKX minSz after reserving base-currency fees",
                remaining_position=position.quantity,
            )
        quote_value = requested_size * execution_price
        if min_notional > 0 and quote_value < min_notional:
            return ExitOrderResult(
                pair, "DUST_REMAINS",
                "Remaining inventory is below OKX minNotional at the fresh OKX ticker price",
                remaining_position=position.quantity,
            )

        order_kwargs = {"instrument":pair,"side":"sell","size":format(requested_size,"f"),"price":format(execution_price,"f")}
        if strategy_id:
            state = self.orders.store.get_exit_state(strategy_id, pair)
            if not state or not bool(state.get("exit_pending")):
                return ExitOrderResult(
                    pair, "BLOCKED",
                    "Persisted strategy exit state is missing; protective SELL blocked",
                    remaining_position=position.quantity,
                )
            exit_candle_ts = state.get("last_candle_ts")
            if isinstance(exit_candle_ts, bool) or not isinstance(exit_candle_ts, int) or exit_candle_ts <= 0:
                return ExitOrderResult(
                    pair, "BLOCKED",
                    "Persisted protective exit candle timestamp is invalid",
                    remaining_position=position.quantity,
                )
            exit_state = ExitState.from_record(state)
            now_ms = self.now_ms()
            if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
                return ExitOrderResult(
                    pair, "BLOCKED", "Local clock is invalid; pending SELL remains persisted",
                    remaining_position=position.quantity,
                )
            if exit_state.exit_attempts >= self.max_exit_attempts:
                return ExitOrderResult(
                    pair, "RETRY_LIMIT_REACHED",
                    "Maximum persisted IOC exit attempts reached; manual review is required",
                    remaining_position=position.quantity,
                )
            if (exit_state.last_exit_attempt_ms > 0
                    and now_ms - exit_state.last_exit_attempt_ms < self.retry_interval_ms):
                return ExitOrderResult(
                    pair, "RETRY_BACKOFF",
                    "Persisted exit retry interval has not elapsed",
                    remaining_position=position.quantity,
                )
            next_attempt = exit_state.exit_attempts + 1
            attempted_state = replace(
                exit_state, exit_attempts=next_attempt, last_exit_attempt_ms=now_ms,
            )
            # Persist the attempt before POST. An unknown outcome is reconciled
            # by clOrdId; the next retry receives a new durable attempt number.
            self.orders.store.save_exit_state(attempted_state, updated_at_ms=now_ms)
            quantity_key = hashlib.sha256(str(position.quantity).encode("utf-8")).hexdigest()[:12]
            signal_id = (
                f"{strategy_id}:{pair}:PENDING_EXIT:{exit_candle_ts}:"
                f"ATTEMPT:{next_attempt}:{quantity_key}"
            )
            order_kwargs.update({
                "strategy_id": strategy_id,
                "signal_candle_ts": str(exit_candle_ts),
                "signal_id": signal_id,
            })
        submitted = self.orders.submit_limit_ioc(**order_kwargs)
        refreshed = self.protection.positions.get_strategy_position(strategy_id,pair) if strategy_id else self.protection.positions.get_position(pair)
        remaining = refreshed.quantity if refreshed.is_open else Decimal("0")
        intent_status = str(submitted.get("intent_status") or "")
        if intent_status != "RECONCILED":
            return ExitOrderResult(
                pair, "WAIT_RECONCILIATION",
                "SELL was acknowledged but its terminal state/accounting is not fully reconciled",
                requested_size, remaining, submitted,
            )
        if remaining <= 0:
            self.protection.reconcile(pair, strategy_id=strategy_id) if strategy_id else self.protection.reconcile(pair)
            return ExitOrderResult(
                pair, "EXIT_COMPLETE", "Confirmed fills flattened the Botko position",
                requested_size, Decimal("0"), submitted,
            )
        if remaining < position.quantity:
            return ExitOrderResult(
                pair, "EXIT_PARTIAL",
                "One IOC SELL was reconciled; remaining inventory stays protected and requires a later step",
                requested_size, remaining, submitted,
            )
        return ExitOrderResult(
            pair, "EXIT_REMAINS",
            "IOC SELL did not reduce confirmed inventory; a bounded persisted retry may follow after backoff",
            requested_size, remaining, submitted,
        )
