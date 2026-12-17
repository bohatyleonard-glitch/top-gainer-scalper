import csv
import io
import unittest

from botko_engine.accounting.service import AccountingService


class BlockpitRebateMappingTests(unittest.TestCase):
    def export_row(self, *, side, rebate, rebate_currency):
        row = {
            "instrument": "BTC-USDC", "trade_id": "trade-1", "order_id": "order-1",
            "client_order_id": "client-1", "side": side, "quantity": "1",
            "net_base_qty": "1", "price": "100", "fee": "0",
            "fee_currency": "USDC", "rebate": rebate,
            "rebate_currency": rebate_currency, "timestamp_ms": 1760000000000,
        }
        service = AccountingService.__new__(AccountingService)
        csv_text = service._tax_csv([row])
        return next(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))

    def test_buy_base_rebate_increases_incoming_base_amount(self):
        row = self.export_row(side="buy", rebate="0.01", rebate_currency="BTC")
        self.assertEqual(row["Incoming Asset"], "BTC")
        self.assertEqual(row["Incoming Amount"], "1.01")
        self.assertEqual(row["Outgoing Amount"], "100")

    def test_buy_quote_rebate_reduces_outgoing_quote_amount(self):
        row = self.export_row(side="buy", rebate="0.1", rebate_currency="USDC")
        self.assertEqual(row["Outgoing Asset"], "USDC")
        self.assertEqual(row["Outgoing Amount"], "99.9")
        self.assertEqual(row["Incoming Amount"], "1")

    def test_sell_base_rebate_reduces_outgoing_base_amount(self):
        row = self.export_row(side="sell", rebate="0.01", rebate_currency="BTC")
        self.assertEqual(row["Outgoing Asset"], "BTC")
        self.assertEqual(row["Outgoing Amount"], "0.99")
        self.assertEqual(row["Incoming Amount"], "100")

    def test_sell_quote_rebate_increases_incoming_quote_amount(self):
        row = self.export_row(side="sell", rebate="0.1", rebate_currency="USDC")
        self.assertEqual(row["Incoming Asset"], "USDC")
        self.assertEqual(row["Incoming Amount"], "100.1")
        self.assertEqual(row["Outgoing Amount"], "1")


if __name__ == "__main__":
    unittest.main()
