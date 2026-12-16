import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from botko_engine.exit_order_coordinator import ExitOrderCoordinator


class ExitOrderCoordinatorTests(unittest.TestCase):
    def make_coordinator(self, *, quantity="0.02", protection_status="EXIT_SIGNAL_PENDING",
                         unresolved=None, intent_status="RECONCILED", remaining=None):
        position = SimpleNamespace(
            is_open=Decimal(quantity) > 0,
            quantity=Decimal(quantity),
        )
        positions = Mock()
        positions.get_position.return_value = position
        protection = Mock()
        protection.positions = positions
        protection.reconcile.return_value = SimpleNamespace(
            status=protection_status, position=position,
        )
        orders = Mock()
        orders.store.list_unresolved_order_intents.return_value = unresolved or []
        orders.max_quote_per_order = Decimal("100")
        orders.okx.get_instrument_rules.return_value = {
            "lotSz": "0.001", "minSz": "0.001", "minNotional": "1",
        }
        after = Decimal(remaining) if remaining is not None else Decimal(quantity)
        orders.submit_limit_ioc.return_value = {
            "intent_status": intent_status, "clOrdId": "BKO123", "ordId": "ord-1",
        }
        positions.get_position.side_effect = [
            position,
            SimpleNamespace(is_open=after > 0, quantity=after),
        ]
        return ExitOrderCoordinator(protection_service=protection, order_service=orders), protection, orders

    def test_requires_persisted_exit_signal_before_sell(self):
        coordinator, _, orders = self.make_coordinator(protection_status="RESTORED")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="50000")
        self.assertEqual(result.status, "NOT_READY")
        orders.submit_limit_ioc.assert_not_called()

    def test_waits_for_existing_unresolved_order_intent(self):
        coordinator, _, orders = self.make_coordinator(unresolved=[{"client_order_id": "BKO-old"}])
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="1000")
        self.assertEqual(result.status, "WAIT_RECONCILIATION")
        orders.submit_limit_ioc.assert_not_called()

    def test_submits_at_most_one_sell_and_reports_remaining_position(self):
        coordinator, _, orders = self.make_coordinator(quantity="0.02", remaining="0.01")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="1000")
        self.assertEqual(result.status, "EXIT_PARTIAL")
        self.assertEqual(result.remaining_position, Decimal("0.01"))
        orders.submit_limit_ioc.assert_called_once()
        kwargs = orders.submit_limit_ioc.call_args.kwargs
        self.assertEqual(kwargs["side"], "sell")
        self.assertEqual(Decimal(kwargs["size"]), Decimal("0.019"))
        self.assertEqual(kwargs["instrument"], "BTC-USDC")

    def test_caps_each_step_to_configured_order_quote_limit(self):
        coordinator, _, orders = self.make_coordinator(quantity="1", remaining="1")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="10")
        self.assertEqual(result.status, "EXIT_PARTIAL")
        submitted_size = Decimal(orders.submit_limit_ioc.call_args.kwargs["size"])
        self.assertLessEqual(submitted_size * Decimal("10"), Decimal("100"))

    def test_waits_when_acknowledged_order_is_not_reconciled(self):
        coordinator, _, orders = self.make_coordinator(
            quantity="0.02", intent_status="ACKNOWLEDGED_PENDING_ACCOUNTING",
        )
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="1000")
        self.assertEqual(result.status, "WAIT_RECONCILIATION")
        self.assertEqual(result.remaining_position, Decimal("0.02"))

    def test_flattened_fill_ledger_completes_and_retires_protection(self):
        coordinator, protection, orders = self.make_coordinator(quantity="0.02", remaining="0")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC", price="1000")
        self.assertEqual(result.status, "EXIT_COMPLETE")
        protection.reconcile.assert_called_with("BTC-USDC")
        orders.submit_limit_ioc.assert_called_once()

    def test_rejects_non_usdc_pair_and_invalid_price(self):
        coordinator, _, orders = self.make_coordinator()
        with self.assertRaisesRegex(ValueError, "USDC"):
            coordinator.execute_pending_exit(instrument="BTC-USDT", price="100")
        with self.assertRaisesRegex(ValueError, "execution price"):
            coordinator.execute_pending_exit(instrument="BTC-USDC", price="NaN")
        orders.submit_limit_ioc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
