import threading
import unittest
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.orders.service import OrderService


class OrderReconciliationConcurrencyTests(unittest.TestCase):
    def test_manual_and_background_reconciliation_are_serialized(self):
        okx = Mock()
        okx.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        okx.get_order_by_client_id.return_value = {"data": [{
            "instId": "BTC-USDC", "clOrdId": "BKO_SERIAL_1", "ordId": "ord-1",
        }]}
        accounting = Mock()
        entered_sync = threading.Event()
        release_sync = threading.Event()
        active_syncs = 0
        max_active_syncs = 0
        counter_lock = threading.Lock()

        def slow_sync(_instrument, _order_id):
            nonlocal active_syncs, max_active_syncs
            with counter_lock:
                active_syncs += 1
                max_active_syncs = max(max_active_syncs, active_syncs)
            entered_sync.set()
            release_sync.wait(timeout=3)
            with counter_lock:
                active_syncs -= 1
            return {"complete": True}

        accounting.sync_order.side_effect = slow_sync
        service = OrderService(
            okx, accounting, max_quote_per_order=Decimal("100")
        )
        errors = []

        def reconcile():
            try:
                service.reconcile_by_client_id(
                    instrument="BTC-USDC", client_order_id="BKO_SERIAL_1"
                )
            except Exception as exc:  # surfaced in the main test thread
                errors.append(exc)

        first = threading.Thread(target=reconcile)
        second = threading.Thread(target=reconcile)
        first.start()
        self.assertTrue(entered_sync.wait(timeout=1))
        second.start()
        second.join(timeout=0.1)
        try:
            self.assertTrue(second.is_alive(), "second reconciliation should wait for the first")
            self.assertEqual(okx.get_order_by_client_id.call_count, 1)
        finally:
            release_sync.set()
            first.join(timeout=2)
            second.join(timeout=2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(max_active_syncs, 1)
        self.assertEqual(okx.get_order_by_client_id.call_count, 2)


if __name__ == "__main__":
    unittest.main()
