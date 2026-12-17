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


if __name__ == "__main__":
    unittest.main()
