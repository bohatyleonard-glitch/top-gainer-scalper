import tempfile
import unittest
from decimal import Decimal

from botko_engine.exit_manager import ExitManager, ExitSettings
from botko_engine.position_protection import PositionProtectionService
from botko_engine.positions import PositionManager
from botko_engine.core.models import ExecutionFill
from botko_engine.storage.sqlite_store import SQLiteStore


class MemoryStore:
    def __init__(self, fills=None):
        self.fills = fills or []
        self.exit_state = None
        self.strategy_exit_states = {}
        self.strategy_fills = {}

    def list_fills(self):
        return list(self.fills)

    def list_strategy_fills(self, strategy_id, instrument=None):
        rows = list(self.strategy_fills.get(strategy_id, []))
        return [row for row in rows if instrument is None or row["instrument"] == instrument]

    def get_exit_state(self, strategy_id, instrument=None):
        if instrument is None:
            instrument, strategy_id = strategy_id, "__legacy__"
        record = (self.exit_state if strategy_id == "__legacy__"
                  else self.strategy_exit_states.get((strategy_id, instrument)))
        if record and record["instrument"] == instrument:
            return dict(record)
        return None

    def save_exit_state(self, state, updated_at_ms):
        if self.exit_state and state.last_candle_ts <= self.exit_state["last_candle_ts"]:
            raise ValueError("stale state")
        record = {
            "strategy_id": state.strategy_id,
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
            "exit_attempts": getattr(state, "exit_attempts", 0),
            "last_exit_attempt_ms": getattr(state, "last_exit_attempt_ms", 0),
        }
        if state.strategy_id == "__legacy__":
            self.exit_state = record
        else:
            self.strategy_exit_states[(state.strategy_id, state.instrument)] = record

    def delete_exit_state(self, strategy_id, instrument=None):
        if instrument is None:
            instrument, strategy_id = strategy_id, "__legacy__"
        if strategy_id == "__legacy__":
            if self.exit_state and self.exit_state["instrument"] == instrument:
                self.exit_state = None
                return True
            return False
        return self.strategy_exit_states.pop((strategy_id, instrument), None) is not None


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

    def test_protective_state_isolated_for_two_strategies_on_same_pair(self):
        service, store = self.service()
        store.strategy_fills = {
            "apex_612_rsi": [buy_fill("1", "100")],
            "fib_breakout": [buy_fill("2", "200")],
        }
        apex = service.process_confirmed_candle(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
            candle=self.candle(1000, "101", "100.8"), updated_at_ms=1100,
        )
        fib = service.process_confirmed_candle(
            instrument="BTC-USDC", strategy_id="fib_breakout",
            candle=self.candle(1000, "201", "200.8"), updated_at_ms=1100,
        )
        self.assertEqual(apex.position.quantity, Decimal("1"))
        self.assertEqual(fib.position.quantity, Decimal("2"))
        self.assertEqual(
            service.reconcile("BTC-USDC", strategy_id="apex_612_rsi").status,
            "RESTORED",
        )
        self.assertEqual(
            service.reconcile("BTC-USDC", strategy_id="fib_breakout").status,
            "RESTORED",
        )

    def test_initializes_strategy_stop_immediately_from_fill_timestamp(self):
        store = MemoryStore()
        store.strategy_fills = {
            "apex_612_rsi": [{
                "instrument": "BTC-USDC", "side": "buy", "quantity": "1",
                "price": "100", "fee": "0", "fee_currency": "USDC",
                "net_base_qty": "1", "rebate": "0", "rebate_currency": "",
                "timestamp_ms": 1_700_000_000_123,
            }]
        }
        service = PositionProtectionService(PositionManager(store), ExitManager(), store)
        result = service.initialize_for_position(
            "BTC-USDC", strategy_id="apex_612_rsi",
            entry_timestamp_ms=1_700_000_000_123,
            interval_ms=900_000, updated_at_ms=1_700_000_000_200,
        )
        self.assertEqual(result.status, "RESTORED")
        state = store.strategy_exit_states[("apex_612_rsi", "BTC-USDC")]
        self.assertEqual(Decimal(state["active_stop_price"]), Decimal("97.4500"))
        self.assertEqual(
            state["last_candle_ts"],
            ((1_700_000_000_123 - 1) // 900_000) * 900_000,
        )

    def test_position_protection_blocks_when_no_initial_stop_is_available(self):
        store = MemoryStore()
        store.strategy_fills = {
            "apex_612_rsi": [{
                "instrument": "BTC-USDC", "side": "buy", "quantity": "1",
                "price": "100", "fee": "0", "fee_currency": "USDC",
                "net_base_qty": "1", "rebate": "0", "rebate_currency": "",
                "timestamp_ms": 1_700_000_000_123,
            }]
        }
        exits = ExitManager(ExitSettings(
            stop_loss_enabled=False, candle_sl_enabled=False,
        ))
        service = PositionProtectionService(PositionManager(store), exits, store)
        result = service.initialize_for_position(
            "BTC-USDC", strategy_id="apex_612_rsi",
            entry_timestamp_ms=1_700_000_000_123,
            interval_ms=900_000, updated_at_ms=1_700_000_000_200,
        )
        self.assertEqual(result.status, "BLOCKED")
        self.assertIsNone(store.strategy_exit_states.get(("apex_612_rsi", "BTC-USDC")))

    def test_strategy_rsi_sell_becomes_persisted_pending_exit(self):
        store = MemoryStore()
        store.strategy_fills = {
            "apex_612_rsi": [{
                "instrument": "BTC-USDC", "side": "buy", "quantity": "1",
                "price": "100", "fee": "0", "fee_currency": "USDC",
                "net_base_qty": "1", "rebate": "0", "rebate_currency": "",
                "timestamp_ms": 1_700_000_000_123,
            }]
        }
        service = PositionProtectionService(PositionManager(store), ExitManager(), store)
        service.initialize_for_position(
            "BTC-USDC", strategy_id="apex_612_rsi",
            entry_timestamp_ms=1_700_000_000_123,
            interval_ms=900_000, updated_at_ms=1_700_000_000_200,
        )
        result = service.mark_exit_pending(
            "BTC-USDC", strategy_id="apex_612_rsi",
            signal_candle_ts=1_700_000_000_000,
            reason="RSI SELL crossunder", updated_at_ms=1_700_000_000_300,
        )
        self.assertEqual(result.status, "EXIT_SIGNAL_PENDING")
        record = store.strategy_exit_states[("apex_612_rsi", "BTC-USDC")]
        self.assertEqual(record["exit_pending"], 1)
        self.assertEqual(record["exit_reason"], "RSI SELL crossunder")
        self.assertEqual(record["exit_attempts"], 0)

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



class SQLitePositionProtectionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(self.temp.name + "/integration.sqlite3")
        self.service = PositionProtectionService(
            PositionManager(self.store), ExitManager(), self.store
        )

    def tearDown(self):
        self.temp.cleanup()

    def persist_fill(self, *, side, order_id, client_order_id, ts, quantity):
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id=order_id, client_order_id=client_order_id,
            trade_id="trade-" + order_id, side=side,
            quantity=Decimal(quantity), price=Decimal("100"),
            fee=Decimal("0"), fee_currency="USDC", timestamp_ms=ts,
            base_currency="BTC", quote_currency="USDC",
            net_base_qty=Decimal(quantity),
        )
        self.store.persist_reconciled_order(
            {
                "account_mode": "DEMO", "exchange": "OKX", "instrument": "BTC-USDC",
                "order_id": order_id, "client_order_id": client_order_id,
                "side": side, "status": "filled", "created_at_ms": ts,
                "updated_at_ms": ts, "acc_fill_sz": quantity, "avg_px": "100",
                "fee": "0", "fee_currency": "USDC", "last_synced_at_ms": ts,
            },
            [fill],
            {"event_type": "TEST_FILL", "reference_id": order_id, "payload": {}},
            ts,
        )

    def test_sqlite_restarts_keep_pending_exit_until_confirmed_sell_fill(self):
        self.persist_fill(side="buy", order_id="buy-1", client_order_id="cl-buy-1",
                          ts=1000, quantity="1")
        triggered = self.service.process_confirmed_candle(
            instrument="BTC-USDC",
            candle={"timestamp_ms": 2000, "high": "100.2", "low": "97.4", "confirmed": True},
            updated_at_ms=2100,
        )
        self.assertEqual(triggered.status, "EXIT_SIGNAL")

        restarted = PositionProtectionService(
            PositionManager(self.store), ExitManager(), self.store
        )
        pending = restarted.reconcile("BTC-USDC")
        self.assertEqual(pending.status, "EXIT_SIGNAL_PENDING")

        self.persist_fill(side="sell", order_id="sell-1", client_order_id="cl-sell-1",
                          ts=3000, quantity="1")
        closed = restarted.reconcile("BTC-USDC")
        self.assertEqual(closed.status, "FLAT")
        self.assertIsNone(self.store.get_exit_state("BTC-USDC"))


if __name__ == "__main__":
    unittest.main()
