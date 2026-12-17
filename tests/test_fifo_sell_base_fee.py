import unittest
from decimal import Decimal

from botko_engine.accounting.fifo import calculate_fifo_realized_pnl


class FIFOSellBaseFeeTests(unittest.TestCase):
    def test_sell_base_currency_fee_is_included_in_inventory_consumed(self):
        rows = [
            {
                "instrument": "BTC-USDC", "trade_id": "buy-1", "side": "buy",
                "quantity": "1", "net_base_qty": "1", "price": "100",
                "fee": "0", "fee_currency": "USDC", "rebate": "0",
                "timestamp_ms": 1,
            },
            {
                "instrument": "BTC-USDC", "trade_id": "sell-1", "side": "sell",
                "quantity": "0.99", "net_base_qty": "1.00", "price": "120",
                "fee": "-0.01", "fee_currency": "BTC", "rebate": "0",
                "timestamp_ms": 2,
            },
        ]

        result = calculate_fifo_realized_pnl(rows)["BTC-USDC:sell-1"]

        self.assertEqual(Decimal(result["cost_basis_usdc"]), Decimal("100"))
        self.assertEqual(Decimal(result["realized_pnl_usdc"]), Decimal("18.80"))
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["matched_cost_basis_known"], "true")
        self.assertEqual(result["full_cost_basis_known"], "true")
        self.assertEqual(result["cost_basis_known"], "true")


    def test_fifo_reports_partial_match_and_exact_inventory_shortfall(self):
        rows = [
            {
                "account_mode": "DEMO", "instrument": "BTC-USDC", "trade_id": "buy-1",
                "side": "buy", "quantity": "0.5", "net_base_qty": "0.5",
                "price": "100", "fee": "0", "fee_currency": "USDC",
                "rebate": "0", "timestamp_ms": 1,
            },
            {
                "account_mode": "DEMO", "instrument": "BTC-USDC", "trade_id": "sell-1",
                "side": "sell", "quantity": "0.75", "net_base_qty": "0.75",
                "price": "120", "fee": "0", "fee_currency": "USDC",
                "rebate": "0", "timestamp_ms": 2,
            },
        ]

        result = calculate_fifo_realized_pnl(rows)["BTC-USDC:sell-1"]

        self.assertEqual(result["status"], "INVENTORY_SHORTFALL")
        self.assertEqual(Decimal(result["requested_base_qty"]), Decimal("0.75"))
        self.assertEqual(Decimal(result["matched_base_qty"]), Decimal("0.5"))
        self.assertEqual(Decimal(result["shortfall_base_qty"]), Decimal("0.25"))
        self.assertEqual(result["account_mode"], "DEMO")
        self.assertEqual(result["matched_cost_basis_known"], "true")
        self.assertEqual(result["full_cost_basis_known"], "false")
        self.assertEqual(result["cost_basis_known"], "false")


if __name__ == "__main__":
    unittest.main()
