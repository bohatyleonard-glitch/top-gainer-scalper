import unittest
from decimal import Decimal

from botko_engine.positions import PositionManager, PositionReconciliationError


class FakeStore:
    def __init__(self, fills):
        self.fills = fills

    def list_fills(self):
        return list(self.fills)


def fill(side, quantity, price, *, fee="0", fee_currency="USDC", net_base_qty=None,
         rebate="0", rebate_currency=""):
    return {
        "instrument": "BTC-USDC", "side": side, "quantity": str(quantity),
        "price": str(price), "fee": str(fee), "fee_currency": fee_currency,
        "net_base_qty": str(net_base_qty if net_base_qty is not None else quantity),
        "rebate": str(rebate), "rebate_currency": rebate_currency,
    }


class PositionManagerTests(unittest.TestCase):
    def test_builds_open_position_from_confirmed_buy_fill(self):
        manager = PositionManager(FakeStore([fill("buy", "0.01", "50000", fee="-5")]))
        position = manager.get_position("BTC-USDC", mark_price="51000")
        self.assertEqual(position.quantity, Decimal("0.01"))
        self.assertEqual(position.cost_basis_usdc, Decimal("505"))
        self.assertEqual(position.average_entry_price, Decimal("50500"))
        self.assertEqual(position.unrealized_pnl_usdc, Decimal("5"))

    def test_base_currency_buy_fee_reduces_inventory(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000", fee="-0.00001", fee_currency="BTC",
                 net_base_qty="0.00999")
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.00999"))
        self.assertEqual(position.cost_basis_usdc, Decimal("500"))

    def test_sell_calculates_realized_pnl_and_remaining_inventory(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.208", net_base_qty="0.004"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.006"))
        self.assertEqual(position.cost_basis_usdc, Decimal("300.000"))
        self.assertEqual(position.realized_pnl_usdc, Decimal("7.792"))

    def test_sell_quote_fee_leaves_base_inventory_equal_to_gross_sold_quantity(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.208", fee_currency="USDC",
                 net_base_qty="0.004"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.006"))
        self.assertEqual(position.realized_pnl_usdc, Decimal("7.792"))

    def test_sell_base_fee_counts_as_extra_base_consumed(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.00001", fee_currency="BTC",
                 net_base_qty="0.00401"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.00599"))

    def test_rejects_sell_that_cannot_be_explained_by_fill_ledger(self):
        manager = PositionManager(FakeStore([fill("sell", "0.001", "50000")]))
        with self.assertRaisesRegex(PositionReconciliationError, "opening inventory"):
            manager.get_position("BTC-USDC")

    def test_rejects_non_usdc_pair(self):
        manager = PositionManager(FakeStore([]))
        with self.assertRaisesRegex(ValueError, "USDC"):
            manager.get_position("BTC-USDT")


if __name__ == "__main__":
    unittest.main()
