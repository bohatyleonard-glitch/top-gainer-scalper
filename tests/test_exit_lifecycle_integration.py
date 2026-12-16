import tempfile
import unittest
from decimal import Decimal
from types import SimpleNamespace

from botko_engine.core.models import ExecutionFill
from botko_engine.exit_manager import ExitManager
from botko_engine.exit_order_coordinator import ExitOrderCoordinator
from botko_engine.position_protection import PositionProtectionService
from botko_engine.positions import PositionManager
from botko_engine.storage.sqlite_store import SQLiteStore


class FakeOKX:
    def __init__(self, now_ms):
        self.now_ms = now_ms
        self.post_calls = 0

    def get_ticker(self, instrument):
        return {"code": "0", "data": [{
            "instId": instrument, "bidPx": "99.5", "last": "99.6",
            "ts": str(self.now_ms),
        }]}

    def get_instrument_rules(self, instrument):
        return {"lotSz": "0.001", "minSz": "0.001", "minNotional": "1"}


class FillWritingOrderService:
    """Exchange boundary fake: every reported fill is persisted to the real SQLite ledger."""

    def __init__(self, store, positions, now_ms):
        self.store = store
        self.positions = positions
        self.okx = FakeOKX(now_ms)
        self.max_quote_per_order = Decimal("1000")
        self.sequence = 0
        self.fills_per_call = [Decimal("0.5"), Decimal("0.495")]

    def submit_limit_ioc(self, *, instrument, side, size, price):
        self.okx.post_calls += 1
        self.sequence += 1
        requested = Decimal(size)
        gross_fill = min(requested, self.fills_per_call.pop(0))
        # Simulate a base-currency fee: the fill consumes slightly more base
        # inventory than the gross quantity credited as sold.
        consumed_base = gross_fill + (Decimal("0.005") if self.sequence == 1 else Decimal("0.005"))
        if self.sequence == 2:
            consumed_base = Decimal("0.5")
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument=instrument,
            order_id=f"demo-sell-{self.sequence}",
            client_order_id=f"BKO-EXIT-{self.sequence}",
            trade_id=f"demo-trade-{self.sequence}", side="sell",
            quantity=gross_fill, price=Decimal(price),
            fee=-(consumed_base - gross_fill), fee_currency="BTC",
            timestamp_ms=self.okx.now_ms + self.sequence,
            base_currency="BTC", quote_currency="USDC",
            net_base_qty=consumed_base,
        )
        self.store.persist_reconciled_order(
            {
                "account_mode": "DEMO", "exchange": "OKX", "instrument": instrument,
                "order_id": fill.order_id, "client_order_id": fill.client_order_id,
                "side": "sell", "status": "filled",
                "created_at_ms": fill.timestamp_ms, "updated_at_ms": fill.timestamp_ms,
                "acc_fill_sz": str(gross_fill), "avg_px": price, "fee": str(fill.fee),
                "fee_currency": "BTC", "last_synced_at_ms": fill.timestamp_ms,
            },
            [fill],
            {"event_type": "DEMO_EXIT_FILL", "reference_id": fill.order_id, "payload": {}},
            fill.timestamp_ms,
        )
        return {
            "intent_status": "RECONCILED", "ordId": fill.order_id,
            "clOrdId": fill.client_order_id, "state": "filled",
        }


class ExitLifecycleIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(self.temp.name + "/botko.sqlite3")
        self.now_ms = 1_000_000
        self.positions = PositionManager(self.store)
        self.protection = PositionProtectionService(
            self.positions, ExitManager(), self.store,
        )
        self.orders = FillWritingOrderService(self.store, self.positions, self.now_ms)
        self._persist_buy_fill()

    def tearDown(self):
        self.temp.cleanup()

    def _persist_buy_fill(self):
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="demo-buy-1", client_order_id="BKO-BUY-1",
            trade_id="demo-buy-trade-1", side="buy",
            quantity=Decimal("1"), price=Decimal("100"),
            fee=Decimal("0"), fee_currency="USDC",
            timestamp_ms=self.now_ms - 10,
            base_currency="BTC", quote_currency="USDC",
            net_base_qty=Decimal("1"),
        )
        self.store.persist_reconciled_order(
            {
                "account_mode": "DEMO", "exchange": "OKX", "instrument": "BTC-USDC",
                "order_id": fill.order_id, "client_order_id": fill.client_order_id,
                "side": "buy", "status": "filled",
                "created_at_ms": fill.timestamp_ms, "updated_at_ms": fill.timestamp_ms,
                "acc_fill_sz": "1", "avg_px": "100", "fee": "0",
                "fee_currency": "USDC", "last_synced_at_ms": fill.timestamp_ms,
            },
            [fill],
            {"event_type": "DEMO_BUY_FILL", "reference_id": fill.order_id, "payload": {}},
            fill.timestamp_ms,
        )

    def _trigger_confirmed_stop(self):
        result = self.protection.process_confirmed_candle(
            instrument="BTC-USDC",
            candle={
                "timestamp_ms": self.now_ms,
                "high": "100.2", "low": "97.4", "confirmed": True,
            },
            updated_at_ms=self.now_ms + 1,
        )
        self.assertEqual(result.status, "EXIT_SIGNAL")
        self.assertEqual(self.protection.reconcile("BTC-USDC").status, "EXIT_SIGNAL_PENDING")

    def test_confirmed_buy_to_partial_exit_restart_and_flat_accounted_position(self):
        self._trigger_confirmed_stop()
        coordinator = ExitOrderCoordinator(
            protection_service=self.protection, order_service=self.orders,
            now_ms=lambda: self.now_ms, max_ticker_age_ms=10_000,
        )

        first = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(first.status, "EXIT_PARTIAL")
        self.assertEqual(first.remaining_position, Decimal("0.5"))
        self.assertEqual(self.orders.okx.post_calls, 1)
        self.assertEqual(self.protection.reconcile("BTC-USDC").status, "EXIT_SIGNAL_PENDING")

        # Restart all stateful services around the same durable SQLite file.
        restarted_positions = PositionManager(self.store)
        restarted_protection = PositionProtectionService(
            restarted_positions, ExitManager(), self.store,
        )
        restarted_orders = FillWritingOrderService(self.store, restarted_positions, self.now_ms)
        restarted_orders.sequence = 1
        restarted_orders.okx.post_calls = 1
        restarted_orders.fills_per_call = [Decimal("0.495")]
        restarted = ExitOrderCoordinator(
            protection_service=restarted_protection, order_service=restarted_orders,
            now_ms=lambda: self.now_ms, max_ticker_age_ms=10_000,
        )

        second = restarted.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(second.status, "EXIT_COMPLETE")
        self.assertEqual(second.remaining_position, Decimal("0"))
        self.assertEqual(restarted_positions.get_position("BTC-USDC").quantity, Decimal("0"))
        self.assertIsNone(self.store.get_exit_state("BTC-USDC"))
        self.assertEqual(len(self.store.list_fills()), 3)
        self.assertEqual(restarted_orders.okx.post_calls, 2)


if __name__ == "__main__":
    unittest.main()
