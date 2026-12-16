import unittest
from decimal import Decimal

from botko_engine.exit_manager import ExitManager
from botko_engine.position_protection import PositionProtectionService
from botko_engine.positions import PositionManager


class MemoryStore:
    def __init__(self, fills=None):
        self.fills = fills or []
        self.exit_state = None

    def list_fills(self):
        return list(self.fills)

    def get_exit_state(self, instrument):
        if self.exit_state and self.exit_state["instrument"] == instrument:
            return dict(self.exit_state)
        return None

    def save_exit_state(self, state, updated_at_ms):
        if self.exit_state and state.last_candle_ts <= self.exit_state["last_candle_ts"]:
            raise ValueError("stale state")
        self.exit_state = {
            "instrument": state.instrument,
            "entry_price": str(state.entry_price),
            "peak_price": str(state.peak_price),
            "active_stop_price": str(state.active_stop_price),
            "break_even_activated": int(state.break_even_activated),
            "trailing_activated": int(state.trailing_activated),
            "last_candle_ts": state.last_candle_ts,
            "updated_at_ms": updated_at_ms,
            "exit_pending": int(state.exit_pending),
            "exit_reason": state.exit_reason,
        }

    def delete_exit_state(self, instrument):
        if self.exit_state and self.exit_state["instrument"] == instrument:
            self.exit_state = None
            return True
        return False


def buy_fill(quantity="1", price="100"):
    return {
        "instrument": "BTC-USDC", "side": "buy", "quantity": quantity,
        "price": price, "fee": "0", "fee_currency": "USDC",
        "net_base_qty": quantity, "rebate": "0", "rebate_currency": "",
    }


def sell_fill(quantity="0.4", price="101"):
    return {
        "instrument": "BTC-USDC", "side": "sell", "quantity": quantity,
        "price": price, "fee": "0", "fee_currency": "USDC",
        "net_base_qty": quantity, "rebate": "0", "rebate_currency": "",
    }


class PositionProtectionServiceTests(unittest.TestCase):
    def service(self, fills=None):
        store = MemoryStore(fills)
        positions = PositionManager(store)
        return PositionProtectionService(positions, ExitManager(), store), store

    def candle(self, ts, high, low):
        return {"timestamp_ms": ts, "high": str(high), "low": str(low), "confirmed": True}

    def test_initializes_protection_from_reconciled_open_position(self):
        service, store = self.service([buy_fill()])
        result = service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(1000, "100.2", "99.8"),
            updated_at_ms=1100,
        )
        self.assertEqual(result.status, "PROTECTED")
        self.assertEqual(result.position.quantity, Decimal("1"))
        self.assertIsNotNone(store.exit_state)
        self.assertEqual(store.exit_state["entry_price"], "100")

    def test_restores_protection_after_restart(self):
        service, store = self.service([buy_fill()])
        service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(1000, "101", "100.8"),
            updated_at_ms=1100,
        )
        new_service = PositionProtectionService(
            PositionManager(store), ExitManager(), store
        )
        restored = new_service.reconcile("BTC-USDC")
        self.assertEqual(restored.status, "RESTORED")
        self.assertEqual(restored.position.quantity, Decimal("1"))

    def test_blocks_when_persisted_entry_differs_from_ledger(self):
        service, store = self.service([buy_fill()])
        service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(1000, "100.2", "100"),
            updated_at_ms=1100,
        )
        store.exit_state["entry_price"] = "99"
        result = service.reconcile("BTC-USDC")
        self.assertEqual(result.status, "BLOCKED")
        self.assertIsNone(result.exit_decision)

    def test_partial_sell_keeps_protection_and_uses_remaining_inventory(self):
        service, store = self.service([buy_fill()])
        service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(1000, "101", "100.8"),
            updated_at_ms=1100,
        )
        store.fills.append(sell_fill())
        result = service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(2000, "101.2", "100.9"),
            updated_at_ms=2100,
        )
        self.assertEqual(result.status, "PROTECTED")
        self.assertEqual(result.position.quantity, Decimal("0.6"))
        self.assertIsNotNone(store.exit_state)

    def test_flat_ledger_retires_stale_protection(self):
        service, store = self.service([buy_fill(), sell_fill("1", "101")])
        store.exit_state = {
            "instrument": "BTC-USDC", "entry_price": "100", "peak_price": "101",
            "active_stop_price": "100.6465", "break_even_activated": 1,
            "trailing_activated": 1, "last_candle_ts": 1000, "updated_at_ms": 1100,
        }
        result = service.reconcile("BTC-USDC")
        self.assertEqual(result.status, "FLAT")
        self.assertIsNone(store.exit_state)

    def test_missing_candle_confirmation_is_rejected(self):
        service, _ = self.service([buy_fill()])
        with self.assertRaisesRegex(ValueError, "confirmed"):
            service.process_confirmed_candle(
                instrument="BTC-USDC",
                candle={"timestamp_ms": 1000, "high": "101", "low": "100", "confirmed": False},
                updated_at_ms=1100,
            )


    def test_repeated_confirmed_candle_is_idempotent(self):
        service, store = self.service([buy_fill()])
        candle = self.candle(1000, "100.2", "99.8")
        first = service.process_confirmed_candle(
            instrument="BTC-USDC", candle=candle, updated_at_ms=1100,
        )
        repeated = service.process_confirmed_candle(
            instrument="BTC-USDC", candle=candle, updated_at_ms=1200,
        )
        self.assertEqual(first.status, "PROTECTED")
        self.assertEqual(repeated.status, "NO_NEW_CANDLE")
        self.assertEqual(store.exit_state["updated_at_ms"], 1100)


    def test_exit_signal_remains_pending_after_restart_until_ledger_flattens(self):
        service, store = self.service([buy_fill()])
        triggered = service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(1000, "100.2", "97.4"),
            updated_at_ms=1100,
        )
        self.assertEqual(triggered.status, "EXIT_SIGNAL")
        restored_service = PositionProtectionService(
            PositionManager(store), ExitManager(), store
        )
        repeated = restored_service.process_confirmed_candle(
            instrument="BTC-USDC", candle=self.candle(2000, "101", "100"),
            updated_at_ms=2100,
        )
        self.assertEqual(repeated.status, "EXIT_SIGNAL")
        self.assertTrue(repeated.exit_decision.should_exit)
        self.assertTrue(store.exit_state["exit_pending"])

    def test_unknown_inventory_fails_closed(self):
        service, _ = self.service([sell_fill()])
        with self.assertRaisesRegex(RuntimeError, "opening inventory"):
            service.reconcile("BTC-USDC")


if __name__ == "__main__":
    unittest.main()
