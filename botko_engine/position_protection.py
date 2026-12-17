"""Reconcile fill-ledger positions with persistent protective exit state.

This service is deliberately read-only with respect to the exchange. It can
restore, advance, or retire local protection state, but it never places orders.
"""
from dataclasses import dataclass
from decimal import Decimal

from botko_engine.exit_manager import ExitDecision, ExitManager, ExitState
from botko_engine.positions import PositionManager, PositionSnapshot


@dataclass(frozen=True)
class ProtectionResult:
    instrument: str
    status: str
    reason: str
    position: PositionSnapshot | None
    exit_decision: ExitDecision | None


class PositionProtectionService:
    """Keep local exit state aligned with confirmed fill-ledger inventory."""

    def __init__(self, position_manager: PositionManager, exit_manager: ExitManager, store):
        self.positions = position_manager
        self.exits = exit_manager
        self.store = store

    def _position(self, pair: str, strategy_id: str | None):
        return self.positions.get_strategy_position(strategy_id, pair) if strategy_id else self.positions.get_position(pair)

    @staticmethod
    def _state_key(strategy_id: str | None) -> str:
        return str(strategy_id or "__legacy__").strip()

    def reconcile(self, instrument: str, strategy_id: str | None = None) -> ProtectionResult:
        pair = str(instrument or "").strip().upper()
        key = self._state_key(strategy_id)
        position = self._position(pair, strategy_id)
        record = self.store.get_exit_state(key, pair) if strategy_id else self.store.get_exit_state(pair)
        if not position.is_open:
            if record is not None:
                self.store.delete_exit_state(key, pair) if strategy_id else self.store.delete_exit_state(pair)
            return ProtectionResult(
                pair, "FLAT", "No open inventory in confirmed fill ledger; stale exit state retired",
                position, None,
            )
        if record is None:
            return ProtectionResult(
                pair, "INITIALIZATION_REQUIRED",
                "Open inventory exists but no persisted protective state is available",
                position, None,
            )
        state = ExitState.from_record(record)
        if state.instrument != pair or state.strategy_id != key:
            raise ValueError("Persisted exit state instrument mismatch")
        if state.entry_price != position.average_entry_price:
            return ProtectionResult(
                pair, "BLOCKED",
                "Persisted protection entry price differs from fill-ledger average entry; manual reconciliation required",
                position, None,
            )
        if state.exit_pending:
            pending = ExitDecision(
                pair, "EXIT", True, state.exit_reason or "Protective exit remains pending",
                state.active_stop_price, state,
            )
            return ProtectionResult(
                pair, "EXIT_SIGNAL_PENDING", pending.reason, position, pending,
            )
        return ProtectionResult(
            pair, "RESTORED", "Position and protective state successfully reconciled",
            position, None,
        )

    def initialize_for_position(
        self, instrument: str, *, strategy_id: str, entry_timestamp_ms: int,
        interval_ms: int = 900_000, updated_at_ms: int,
        candle_payload: dict | None = None, candle_type: str = "normal",
    ) -> ProtectionResult:
        """Persist the initial stop immediately after a confirmed BUY fill.

        The stored cursor is the candle immediately before the fill's candle.
        This lets replay include the candle only when the fill occurred exactly
        at its open; otherwise replay starts at the next full candle.
        """
        pair = str(instrument or "").strip().upper()
        key = str(strategy_id or "").strip()
        if not key:
            raise ValueError("Strategy ID is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT instruments are supported")
        if isinstance(entry_timestamp_ms, bool) or not isinstance(entry_timestamp_ms, int) or entry_timestamp_ms <= 0:
            raise ValueError("Invalid position entry timestamp")
        if isinstance(interval_ms, bool) or not isinstance(interval_ms, int) or interval_ms <= 0:
            raise ValueError("Invalid candle interval")
        if isinstance(updated_at_ms, bool) or not isinstance(updated_at_ms, int) or updated_at_ms <= 0:
            raise ValueError("Invalid protection update timestamp")

        position = self._position(pair, key)
        if not position.is_open or position.quantity <= 0 or position.average_entry_price <= 0:
            return ProtectionResult(
                pair, "FLAT", "No confirmed strategy-owned inventory to protect", position, None
            )
        existing = self.store.get_exit_state(key, pair)
        if existing is not None:
            return self.reconcile(pair, strategy_id=key)

        initial_stop = self.exits.initial_stop_price(
            entry_price=position.average_entry_price,
            candle_payload=candle_payload,
            entry_timestamp_ms=entry_timestamp_ms,
            candle_type=candle_type,
        )
        if initial_stop <= 0 or initial_stop >= position.average_entry_price:
            return ProtectionResult(
                pair, "BLOCKED",
                "No valid initial protective stop is available; position remains unprotected",
                position, None,
            )
        previous_candle_open = ((entry_timestamp_ms - 1) // interval_ms) * interval_ms
        if previous_candle_open <= 0:
            raise ValueError("Cannot establish a prior candle cursor for this position")
        state = ExitState(
            instrument=pair,
            entry_price=position.average_entry_price,
            peak_price=position.average_entry_price,
            active_stop_price=initial_stop,
            last_candle_ts=previous_candle_open,
            strategy_id=key,
        )
        self.store.save_exit_state(state, updated_at_ms=updated_at_ms)
        return self.reconcile(pair, strategy_id=key)

    def mark_exit_pending(
        self, instrument: str, *, strategy_id: str, signal_candle_ts: int,
        reason: str, updated_at_ms: int,
    ) -> ProtectionResult:
        """Persist an RSI/strategy exit so it survives candle changes and restarts."""
        pair = str(instrument or "").strip().upper()
        key = str(strategy_id or "").strip()
        if not key:
            raise ValueError("Strategy ID is required")
        if not pair.endswith("-USDC") or pair.count("-") != 1:
            raise ValueError("Only USDC-quoted SPOT instruments are supported")
        if isinstance(signal_candle_ts, bool) or not isinstance(signal_candle_ts, int) or signal_candle_ts <= 0:
            raise ValueError("Invalid strategy exit candle timestamp")
        if isinstance(updated_at_ms, bool) or not isinstance(updated_at_ms, int) or updated_at_ms <= 0:
            raise ValueError("Invalid strategy exit update timestamp")
        position = self._position(pair, key)
        if not position.is_open or position.quantity <= 0:
            return ProtectionResult(pair, "FLAT", "No confirmed strategy inventory to exit", position, None)
        record = self.store.get_exit_state(key, pair)
        if record is None:
            return ProtectionResult(
                pair, "INITIALIZATION_REQUIRED",
                "Protective state must be initialized before a strategy exit is persisted",
                position, None,
            )
        state = ExitState.from_record(record)
        if state.instrument != pair or state.strategy_id != key or state.entry_price != position.average_entry_price:
            return ProtectionResult(
                pair, "BLOCKED", "Persisted protection does not match the strategy fill ledger",
                position, None,
            )
        if state.exit_pending:
            pending = ExitDecision(
                pair, "EXIT", True, state.exit_reason or "Exit remains pending",
                state.active_stop_price, state,
            )
            return ProtectionResult(pair, "EXIT_SIGNAL_PENDING", pending.reason, position, pending)
        if signal_candle_ts < state.last_candle_ts:
            return ProtectionResult(
                pair, "BLOCKED", "Strategy exit signal is older than persisted protection state",
                position, None,
            )
        pending_state = ExitState(
            instrument=state.instrument,
            entry_price=state.entry_price,
            peak_price=state.peak_price,
            active_stop_price=state.active_stop_price,
            break_even_activated=state.break_even_activated,
            trailing_activated=state.trailing_activated,
            last_candle_ts=signal_candle_ts,
            exit_pending=True,
            exit_reason=str(reason or "Strategy exit signal")[:240],
            strategy_id=key,
            exit_attempts=0,
            last_exit_attempt_ms=0,
        )
        self.store.save_exit_state(pending_state, updated_at_ms=updated_at_ms)
        return self.reconcile(pair, strategy_id=key)

    def process_confirmed_candle(
        self, *, instrument: str, candle: dict, updated_at_ms: int,
        strategy_id: str | None = None,
    ) -> ProtectionResult:
        pair = str(instrument or "").strip().upper()
        key = self._state_key(strategy_id)
        position = self._position(pair, strategy_id)
        record = self.store.get_exit_state(key, pair) if strategy_id else self.store.get_exit_state(pair)
        if not position.is_open:
            if record is not None:
                self.store.delete_exit_state(key, pair) if strategy_id else self.store.delete_exit_state(pair)
            return ProtectionResult(
                pair, "FLAT", "No open inventory in confirmed fill ledger; stale exit state retired",
                position, None,
            )
        if position.average_entry_price <= 0 or position.quantity <= 0:
            return ProtectionResult(
                pair, "BLOCKED", "Fill-ledger position has invalid quantity or average entry",
                position, None,
            )
        state = ExitState.from_record(record) if record is not None else None
        if state is not None:
            if (state.instrument != pair or state.strategy_id != key
                    or state.entry_price != position.average_entry_price):
                return ProtectionResult(
                    pair, "BLOCKED",
                    "Persisted protection does not match the fill-ledger position; manual reconciliation required",
                    position, None,
                )
            if state.exit_pending:
                pending = ExitDecision(
                    pair, "EXIT", True, state.exit_reason or "Protective exit remains pending",
                    state.active_stop_price, state,
                )
                return ProtectionResult(pair, "EXIT_SIGNAL", pending.reason, position, pending)
            candle_ts = candle.get("timestamp_ms") if isinstance(candle, dict) else None
            if isinstance(candle_ts, bool) or not isinstance(candle_ts, int) or candle_ts <= 0:
                raise ValueError("Invalid confirmed candle timestamp")
            stored_ts = record.get("last_candle_ts")
            if isinstance(stored_ts, bool) or not isinstance(stored_ts, int) or stored_ts <= 0:
                return ProtectionResult(
                    pair, "BLOCKED", "Persisted protective state has an invalid timestamp",
                    position, None,
                )
            if candle_ts == stored_ts:
                return ProtectionResult(
                    pair, "NO_NEW_CANDLE", "Latest confirmed candle was already processed",
                    position, None,
                )
            if candle_ts < stored_ts:
                return ProtectionResult(
                    pair, "BLOCKED", "Received candle is older than persisted protective state",
                    position, None,
                )
        decision = self.exits.evaluate(
            instrument=pair,
            entry_price=position.average_entry_price,
            quantity=position.quantity,
            candle=candle,
            state=state,
            strategy_id=key,
        )
        self.store.save_exit_state(decision.state, updated_at_ms=updated_at_ms)
        status = "EXIT_SIGNAL" if decision.should_exit else (
            "PROTECTED" if decision.stop_price > 0 else "UNPROTECTED"
        )
        return ProtectionResult(pair, status, decision.reason, position, decision)
