import unittest
from decimal import Decimal

from botko_engine.fee_policy import (
    SELL_BASE_FEE_RESERVE_FACTOR,
    max_sellable_base,
    required_base_balance,
)


class SellFeePolicyTests(unittest.TestCase):
    def test_sellable_quantity_uses_shared_reserve_and_rounds_down_to_lot(self):
        self.assertEqual(SELL_BASE_FEE_RESERVE_FACTOR, Decimal("1.01"))
        self.assertEqual(
            max_sellable_base(Decimal("0.02"), Decimal("0.001")),
            Decimal("0.019"),
        )

    def test_required_exchange_balance_includes_same_reserve_factor(self):
        self.assertEqual(
            required_base_balance(Decimal("0.019")),
            Decimal("0.01919"),
        )

    def test_reserve_never_allows_sell_size_above_inventory(self):
        inventory = Decimal("0.123456")
        lot = Decimal("0.0001")
        sellable = max_sellable_base(inventory, lot)
        self.assertLessEqual(sellable * SELL_BASE_FEE_RESERVE_FACTOR, inventory)
        self.assertLessEqual(sellable, inventory)

    def test_quote_currency_sell_fee_can_leave_uncloseable_base_dust(self):
        # A quote-currency SELL fee does not consume extra BTC, but the
        # conservative 1% reserve still withholds BTC from each IOC step.
        inventory = Decimal("0.02")
        lot = Decimal("0.001")
        first_sell = max_sellable_base(inventory, lot)
        self.assertEqual(first_sell, Decimal("0.019"))
        inventory -= first_sell  # quote fee leaves base inventory unchanged
        self.assertEqual(inventory, Decimal("0.001"))
        next_sell = max_sellable_base(inventory, lot)
        self.assertEqual(next_sell, Decimal("0.000"))

    def test_invalid_inventory_and_lot_are_rejected(self):
        with self.assertRaises(ValueError):
            max_sellable_base(Decimal("-0.1"), Decimal("0.001"))
        with self.assertRaises(ValueError):
            max_sellable_base(Decimal("1"), Decimal("0"))
        with self.assertRaises(ValueError):
            required_base_balance(Decimal("0"))


if __name__ == "__main__":
    unittest.main()
