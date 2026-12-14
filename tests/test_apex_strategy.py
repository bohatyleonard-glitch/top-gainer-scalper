import unittest
from botko_engine.strategy.apex_612 import (
    Apex612Settings, Apex612Strategy, compute_heikin_ashi_closes,
    compute_tradingview_rsi_series, smooth_rsi_series,
)


class Apex612MathTests(unittest.TestCase):
    def test_rsi_is_bounded_and_seeded_after_length(self):
        closes = [100 + i for i in range(25)]
        values = compute_tradingview_rsi_series(closes, 14)
        self.assertIsNone(values[13])
        self.assertEqual(values[14], 100.0)
        self.assertEqual(values[-1], 100.0)

    def test_sma_smoothing_preserves_none_prefix(self):
        values = [None, None, 10.0, 20.0, 30.0, 40.0]
        smoothed = smooth_rsi_series(values, "SMA", 3)
        self.assertEqual(smoothed[:4], [None, None, None, None])
        self.assertEqual(smoothed[4], 20.0)
        self.assertEqual(smoothed[5], 30.0)

    def test_heikin_ashi_close(self):
        candles = [["1", "10", "14", "8", "12"], ["2", "12", "16", "10", "14"]]
        self.assertEqual(compute_heikin_ashi_closes(candles), [11.0, 13.0])

    def test_strategy_returns_wait_when_candles_missing(self):
        strategy = Apex612Strategy(lambda *_: {"code": "0", "data": []})
        result = strategy.evaluate("SOL-USDC", "15m")
        self.assertEqual(result["signal"], "NO_DATA")
        self.assertFalse(result["buy"])
        self.assertFalse(result["sell"])

    def test_strategy_is_signal_only_and_has_default_three_zones(self):
        settings = Apex612Settings()
        self.assertTrue(settings.rsi_buy1_enabled)
        self.assertTrue(settings.rsi_buy2_enabled)
        self.assertTrue(settings.rsi_buy3_enabled)
        self.assertEqual((settings.rsi_buy1_level, settings.rsi_buy2_level, settings.rsi_buy3_level), (35.0, 40.0, 52.0))
        self.assertEqual(settings.rsi_sell_level, 70.0)
        self.assertTrue(settings.rsi_smooth_enabled)
        self.assertEqual(settings.rsi_smooth_type, "SMA")
        self.assertEqual(settings.rsi_smooth_len, 3)


if __name__ == "__main__":
    unittest.main()
