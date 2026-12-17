import unittest
from decimal import Decimal

from botko_engine.exit_manager import ExitManager, ExitSettings


class ExitManagerTests(unittest.TestCase):
    def candle(self, ts, high, low, confirmed=True):
        return {
            "timestamp_ms": ts, "high": str(high), "low": str(low),
            "confirmed": confirmed,
        }

    def test_initial_stop_loss_is_checked(self):
        manager = ExitManager()
        result = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.2", "97.4"),
        )
        self.assertTrue(result.should_exit)
        self.assertEqual(result.action, "EXIT")
        self.assertEqual(result.stop_price, Decimal("97.4500"))

    def test_break_even_raises_stop_for_next_candle(self):
        manager = ExitManager()
        first = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.6", "100.1"),
        )
        self.assertFalse(first.should_exit)
        self.assertTrue(first.state.break_even_activated)
        self.assertEqual(first.stop_price, Decimal("100.4500"))
        second = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(2, "100.5", "100.4"), state=first.state,
        )
        self.assertTrue(second.should_exit)
        self.assertEqual(second.stop_price, Decimal("100.4500"))

    def test_trailing_stop_tracks_peak(self):
        manager = ExitManager()
        first = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "101", "100.8"),
        )
        self.assertTrue(first.state.trailing_activated)
        self.assertEqual(first.state.peak_price, Decimal("101"))
        self.assertEqual(first.stop_price, Decimal("100.6465"))
        second = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(2, "102", "100.8"), state=first.state,
        )
        self.assertFalse(second.should_exit)
        self.assertEqual(second.state.peak_price, Decimal("102"))
        self.assertEqual(second.stop_price, Decimal("101.6430"))

    def test_new_trailing_stop_is_not_assumed_hit_in_same_candle(self):
        manager = ExitManager()
        result = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "101", "100.5"),
        )
        self.assertFalse(result.should_exit)
        self.assertGreater(result.stop_price, Decimal("100.5"))


    def test_triggered_exit_remains_pending_on_later_candles(self):
        manager = ExitManager()
        first = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.2", "97.4"),
        )
        self.assertTrue(first.should_exit)
        self.assertTrue(first.state.exit_pending)
        second = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(2, "101", "100.5"), state=first.state,
        )
        self.assertTrue(second.should_exit)
        self.assertEqual(second.action, "EXIT")
        self.assertEqual(second.state.exit_reason, first.state.exit_reason)

    def test_only_confirmed_candles_are_accepted(self):
        with self.assertRaisesRegex(ValueError, "confirmed"):
            ExitManager().evaluate(
                instrument="BTC-USDC", entry_price="100", quantity="1",
                candle=self.candle(1, "101", "100", confirmed=False),
            )

    def test_duplicate_or_old_candle_is_rejected(self):
        manager = ExitManager()
        first = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(10, "100.2", "100"),
        )
        with self.assertRaisesRegex(ValueError, "Duplicate or out-of-order"):
            manager.evaluate(
                instrument="BTC-USDC", entry_price="100", quantity="1",
                candle=self.candle(10, "100.3", "100"), state=first.state,
            )

    def test_exit_state_cannot_be_reused_by_another_strategy(self):
        first = ExitManager().evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.2", "100"),
            strategy_id="apex_612_rsi",
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            ExitManager().evaluate(
                instrument="BTC-USDC", entry_price="100", quantity="1",
                candle=self.candle(2, "100.3", "100.1"),
                state=first.state, strategy_id="fib_breakout",
            )

    def test_state_cannot_be_reused_for_another_instrument(self):
        first = ExitManager().evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.2", "100"),
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            ExitManager().evaluate(
                instrument="ETH-USDC", entry_price="100", quantity="1",
                candle=self.candle(2, "100.2", "100"), state=first.state,
            )

    def test_invalid_ohlc_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "high cannot be below"):
            ExitManager().evaluate(
                instrument="BTC-USDC", entry_price="100", quantity="1",
                candle=self.candle(1, "99", "100"),
            )

    def test_non_usdc_pair_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "USDC"):
            ExitManager().evaluate(
                instrument="BTC-USDT", entry_price="100", quantity="1",
                candle=self.candle(1, "101", "100"),
            )


    def test_disabled_stop_can_persist_state_before_profit_protection_activates(self):
        manager = ExitManager(ExitSettings(stop_loss_enabled=False))
        first = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(1, "100.1", "99"),
        )
        self.assertEqual(first.stop_price, Decimal("0"))
        second = manager.evaluate(
            instrument="BTC-USDC", entry_price="100", quantity="1",
            candle=self.candle(2, "100.2", "99"), state=first.state,
        )
        self.assertFalse(second.should_exit)

    def test_optional_candle_wick_sl_uses_lowest_of_last_two_confirmed_candles(self):
        manager = ExitManager(ExitSettings(
            candle_sl_enabled=True, candle_sl_lookback=2,
        ))
        payload = {"code": "0", "data": [
            ["1700002700000", "100", "104", "96", "102", "1", "1", "1", "0"],
            ["1700001800000", "100", "104", "98", "102", "1", "1", "1", "1"],
            ["1700000900000", "100", "105", "97", "103", "1", "1", "1", "1"],
            ["1700000000000", "100", "106", "95", "104", "1", "1", "1", "1"],
        ]}
        stop = manager.initial_stop_price(
            entry_price="100", candle_payload=payload,
            entry_timestamp_ms=1_700_001_800_000, candle_type="normal",
        )
        self.assertEqual(stop, Decimal("97"))

    def test_candle_wick_sl_falls_back_to_percentage_when_history_is_unavailable(self):
        manager = ExitManager(ExitSettings(
            candle_sl_enabled=True, candle_sl_lookback=2,
        ))
        stop = manager.initial_stop_price(
            entry_price="100", candle_payload={"code": "0", "data": []},
            entry_timestamp_ms=1_700_001_800_000,
        )
        self.assertEqual(stop, Decimal("97.4500"))

    def test_candle_wick_sl_can_be_the_only_initial_stop(self):
        manager = ExitManager(ExitSettings(
            stop_loss_enabled=False, candle_sl_enabled=True, candle_sl_lookback=2,
        ))
        payload = {"code": "0", "data": [
            ["1700001800000", "100", "103", "96", "101", "1", "1", "1", "0"],
            ["1700000900000", "100", "103", "98", "101", "1", "1", "1", "1"],
            ["1700000000000", "100", "105", "97", "102", "1", "1", "1", "1"],
        ]}
        stop = manager.initial_stop_price(
            entry_price="100", candle_payload=payload,
            entry_timestamp_ms=1_700_000_900_000,
        )
        self.assertEqual(stop, Decimal("97"))

    def test_invalid_candle_wick_lookback_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "lookback"):
            ExitSettings(candle_sl_enabled=True, candle_sl_lookback=4)

    def test_exit_settings_validate_relationships(self):
        with self.assertRaisesRegex(ValueError, "below its activation"):
            ExitSettings(
                break_even_activation_pct=Decimal("0.4"),
                break_even_reserve_pct=Decimal("0.5"),
            )


if __name__ == "__main__":
    unittest.main()
