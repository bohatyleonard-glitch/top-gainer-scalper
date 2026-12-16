import unittest
from decimal import Decimal

from botko_engine.risk import RiskLimits, RiskManager


class RiskManagerTests(unittest.TestCase):
    def setUp(self):
        self.risk = RiskManager(RiskLimits(
            max_order_usdc=Decimal("100"),
            max_position_usdc=Decimal("200"),
            max_total_exposure_usdc=Decimal("300"),
            max_open_positions=4,
            risk_per_trade_pct=Decimal("1"),
            usdc_reserve_pct=Decimal("1"),
        ))

    def assess(self, **overrides):
        args = dict(
            instrument="BTC-USDC", available_usdc="1000", equity_usdc="10000",
            entry_price="50000", stop_price="49000", current_position_usdc="0",
            total_exposure_usdc="0", open_positions=0, lot_size="0.0001",
            min_size="0.0001", min_notional_usdc="1",
        )
        args.update(overrides)
        return self.risk.assess_buy(**args)

    def test_sizes_buy_with_order_cap_and_lot_rounding(self):
        result = self.assess()
        self.assertTrue(result.approved)
        self.assertEqual(result.quote_value_usdc, Decimal("100.0000"))
        self.assertEqual(result.quantity, Decimal("0.0020"))
        self.assertEqual(result.risk_amount_usdc, Decimal("2.000000"))

    def test_respects_remaining_position_and_portfolio_exposure(self):
        result = self.assess(current_position_usdc="175", total_exposure_usdc="290")
        self.assertTrue(result.approved)
        self.assertLessEqual(result.quote_value_usdc, Decimal("10"))

    def test_blocks_when_max_positions_reached(self):
        result = self.assess(open_positions=4)
        self.assertFalse(result.approved)
        self.assertIn("Maximum number", result.reason)

    def test_blocks_when_no_spendable_usdc(self):
        result = self.assess(available_usdc="0.5")
        self.assertFalse(result.approved)

    def test_blocks_stop_above_or_equal_to_entry(self):
        result = self.assess(stop_price="50000")
        self.assertFalse(result.approved)
        self.assertIn("below entry", result.reason)

    def test_rejects_non_usdc_pair(self):
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.assess(instrument="BTC-USDT")

    def test_rejects_non_finite_values(self):
        with self.assertRaises(ValueError):
            self.assess(available_usdc="NaN")

    def test_respects_exchange_minimum_size_and_notional(self):
        result = self.assess(min_size="0.01")
        self.assertFalse(result.approved)
        self.assertIn("minimum size", result.reason)
        result = self.assess(min_notional_usdc="200")
        self.assertFalse(result.approved)
        self.assertIn("minimum notional", result.reason)


if __name__ == "__main__":
    unittest.main()
