import unittest
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.orders.service import OrderService, OrderOutcomeUnknown


class OrderServiceTests(unittest.TestCase):
    def make_service(self):
        okx = Mock()
        okx.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        okx.get_instrument_rules.return_value = {
            "state": "live", "quoteCcy": "USDC", "lotSz": "0.0001",
            "tickSz": "0.1", "minSz": "0.0001", "minNotional": "1",
        }
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "1000"}]}]}
        okx.place_limit_ioc_order.return_value = {"code": "0", "data": [{"sCode": "0", "ordId": "ord-1"}]}
        accounting = Mock()
        accounting.sync_order.return_value = {"complete": True, "fills_inserted": 1}
        return OrderService(okx, accounting, max_quote_per_order=Decimal("100")), okx, accounting

    def test_buy_order_is_normalized_and_reconciled(self):
        service, okx, accounting = self.make_service()
        result = service.submit_limit_ioc(instrument="btc-usdc", side="BUY", size="0.00109", price="50000.09")
        self.assertEqual(result["mode"], "DEMO")
        self.assertEqual(result["size"], "0.0010")
        self.assertEqual(result["limit_price"], "50000.0")
        self.assertEqual(result["ordId"], "ord-1")
        okx.place_limit_ioc_order.assert_called_once()
        accounting.sync_order.assert_called_once_with("BTC-USDC", "ord-1")

    def test_order_above_safety_cap_is_rejected(self):
        service, okx, _ = self.make_service()
        with self.assertRaisesRegex(ValueError, "prekračuje DEMO limit"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.01", price="20000")
        okx.place_limit_ioc_order.assert_not_called()

    def test_insufficient_quote_balance_is_rejected(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "10"}]}]}
        with self.assertRaisesRegex(ValueError, "Nedostatočný dostupný zostatok"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.01", price="5000")
        okx.place_limit_ioc_order.assert_not_called()

    def test_sell_checks_base_balance(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "BTC", "availBal": "0.02"}]}]}
        result = service.submit_limit_ioc(instrument="BTC-USDC", side="sell", size="0.001", price="50000")
        self.assertEqual(result["side"], "SELL")
        okx.get_balance.assert_called_once_with("BTC")

    def test_uncertain_post_is_never_retried_and_returns_client_id_for_reconcile(self):
        service, okx, _ = self.make_service()
        okx.place_limit_ioc_order.side_effect = TimeoutError("simulated timeout")
        with self.assertRaises(OrderOutcomeUnknown) as caught:
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertTrue(caught.exception.client_order_id.startswith("BKO"))
        okx.place_limit_ioc_order.assert_called_once()

    def test_reconcile_by_client_id_only_reads_and_syncs_existing_order(self):
        service, okx, accounting = self.make_service()
        okx.get_order_by_client_id.return_value = {"code": "0", "data": [{"ordId": "ord-2"}]}
        result = service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKO123456789")
        self.assertTrue(result["resolved"])
        self.assertEqual(result["ordId"], "ord-2")
        okx.place_limit_ioc_order.assert_not_called()
        accounting.sync_order.assert_called_once_with("BTC-USDC", "ord-2")

    def test_manual_orders_have_short_global_submission_pause(self):
        service, okx, _ = self.make_service()
        service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        with self.assertRaisesRegex(ValueError, "aspoň 2 sekundy"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)


if __name__ == "__main__":
    unittest.main()
