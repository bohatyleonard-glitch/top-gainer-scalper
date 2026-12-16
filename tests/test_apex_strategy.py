import time
import unittest

from botko_engine.strategy.apex_612 import (
    Apex612Settings,
    Apex612Strategy,
    compute_heikin_ashi_closes,
    compute_tradingview_rsi_series,
    smooth_rsi_series,
)


class Apex612MathTests(unittest.TestCase):
    def test_rsi_is_seeded_after_length_and_bounded(self):
        closes = [100 + i for i in range(25)]
        values = compute_tradingview_rsi_series(closes, 14)
        self.assertIsNone(values[13])
        self.assertEqual(values[14], 100.0)
        self.assertEqual(values[-1], 100.0)
        self.assertTrue(all(v is None or 0.0 <= v <= 100.0 for v in values))

    def test_rsi_handles_falling_prices(self):
        closes = [100 - i for i in range(25)]
        values = compute_tradingview_rsi_series(closes, 14)
        self.assertEqual(values[14], 0.0)
        self.assertEqual(values[-1], 0.0)

    def test_sma_smoothing_preserves_none_prefix(self):
        values = [None, None, 10.0, 20.0, 30.0, 40.0]
        smoothed = smooth_rsi_series(values, "SMA", 3)
        self.assertEqual(smoothed[:4], [None, None, None, None])
        self.assertEqual(smoothed[4], 20.0)
        self.assertEqual(smoothed[5], 30.0)

    def test_heikin_ashi_close(self):
        candles = [["1", "10", "14", "8", "12"], ["2", "12", "16", "10", "14"]]
        self.assertEqual(compute_heikin_ashi_closes(candles), [11.0, 13.0])

    def test_settings_reject_invalid_rsi_length(self):
        settings = Apex612Settings(rsi_len=1)
        with self.assertRaises(ValueError):
            settings.validate()

    def test_settings_reject_invalid_candle_type(self):
        settings = Apex612Settings(candle_type="unknown")
        with self.assertRaises(ValueError):
            settings.validate()

    def test_default_cooldown_is_120_seconds(self):
        settings = Apex612Settings()
        self.assertEqual(settings.reentry_cooldown_sec, 120.0)


class Apex612EvaluationTests(unittest.TestCase):
    SYMBOL = "SOL-USDC"

    def make_response(self, *, confirmed=True, count=40, newest_confirmed=False):
        """Build OKX-style newest-first candles; newest candle is forming by default."""
        chronological = []
        for i in range(count):
            confirm = "1" if confirmed else "0"
            if i == count - 1 and not newest_confirmed:
                confirm = "0"
            chronological.append([str(1_700_000_000_000 + i * 900_000), "100", "101", "99", str(100 + i * 0.1), "10", "1000", "0", confirm])
        return {"code": "0", "data": list(reversed(chronological))}

    def make_strategy(self, settings=None, *, response=None, responses=None):
        responses = responses or {}

        def reader(symbol, tf, limit):
            if tf in responses:
                return responses[tf]
            return response if response is not None else self.make_response()

        return Apex612Strategy(reader, settings or Apex612Settings(rsi_15m_filter_enabled=False))

    @staticmethod
    def set_rsi_values(strategy, previous, current, filter_value=None):
        calls = {"count": 0}

        def fake_rsi(closes):
            calls["count"] += 1
            values = [50.0] * len(closes)
            values[-2] = previous
            values[-1] = current if calls["count"] == 1 or filter_value is None else filter_value
            return values

        strategy._rsi = fake_rsi
        return calls

    def test_missing_candles_returns_no_data(self):
        strategy = self.make_strategy(response={"code": "0", "data": []})
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "NO_DATA")
        self.assertFalse(result["buy"])
        self.assertFalse(result["sell"])

    def test_unconfirmed_history_is_not_used(self):
        response = self.make_response(confirmed=False)
        strategy = self.make_strategy(response=response)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "NO_DATA")
        self.assertIn("potvrdených", result["block_reason"])

    def test_latest_candle_is_used_when_okx_marks_it_confirmed(self):
        response = self.make_response(newest_confirmed=True)
        strategy = self.make_strategy(response=response)
        self.set_rsi_values(strategy, 34.0, 36.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        expected_latest_ts = str(1_700_000_000_000 + 39 * 900_000)
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["signal_candle_ts"], expected_latest_ts)

    def test_reported_price_matches_last_confirmed_signal_candle(self):
        response = self.make_response(newest_confirmed=False)
        # Give the still-forming newest candle a deliberately different price.
        response["data"][0][4] = "9999"
        strategy = self.make_strategy(response=response)
        self.set_rsi_values(strategy, 36.0, 37.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        confirmed_close = float(response["data"][1][4])
        self.assertEqual(result["signal_candle_ts"], response["data"][1][0])
        self.assertEqual(result["price"], confirmed_close)
        self.assertNotEqual(result["price"], 9999.0)

    def test_buy1_cross_generates_buy(self):
        strategy = self.make_strategy()
        self.set_rsi_values(strategy, 34.0, 36.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "BUY")
        self.assertTrue(result["buy"])
        self.assertEqual(result["buy_zone"], "BUY1 (35)")

    def test_buy2_cross_generates_buy2(self):
        strategy = self.make_strategy()
        self.set_rsi_values(strategy, 39.0, 41.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["buy_zone"], "BUY2 (40)")

    def test_buy3_cross_generates_buy3(self):
        strategy = self.make_strategy()
        self.set_rsi_values(strategy, 51.0, 53.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["buy_zone"], "BUY3 (52)")

    def test_no_buy_without_crossing_a_level(self):
        strategy = self.make_strategy()
        self.set_rsi_values(strategy, 36.0, 37.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertNotEqual(result["signal"], "BUY")
        self.assertFalse(result["buy"])

    def test_buy_is_blocked_when_position_is_already_active(self):
        strategy = self.make_strategy()
        strategy.active_positions.add("SOL")
        self.set_rsi_values(strategy, 34.0, 36.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "HOLD")
        self.assertFalse(result["buy"])

    def test_post_sell_reentry_on_buy2_cross(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        strategy.mark_sell(self.SYMBOL, "sell-candle")
        strategy.last_trade_time["SOL"] = time.time() - 121
        self.set_rsi_values(strategy, 38.0, 41.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertTrue(result["buy"])
        self.assertEqual(result["buy_zone"], "BUY2 (40)")
        self.assertFalse(strategy.awaiting_fresh_buy["SOL"])

    def test_post_sell_reentry_on_buy3_cross(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        strategy.mark_sell(self.SYMBOL, "sell-candle")
        strategy.last_trade_time["SOL"] = time.time() - 121
        self.set_rsi_values(strategy, 51.0, 53.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertTrue(result["buy"])
        self.assertEqual(result["buy_zone"], "BUY3 (52)")

    def test_post_sell_crossing_multiple_buy_levels_selects_lowest(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        strategy.mark_sell(self.SYMBOL, "sell-candle")
        strategy.last_trade_time["SOL"] = time.time() - 121
        self.set_rsi_values(strategy, 34.0, 55.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertTrue(result["buy"])
        self.assertEqual(result["buy_zone"], "BUY1 (35)")

    def test_sell_cross_only_exits_an_active_position(self):
        strategy = self.make_strategy()
        strategy.active_positions.add("SOL")
        self.set_rsi_values(strategy, 71.0, 69.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertEqual(result["signal"], "SELL")
        self.assertTrue(result["sell"])

    def test_sell_cross_does_not_create_sell_without_active_position(self):
        strategy = self.make_strategy()
        self.set_rsi_values(strategy, 71.0, 69.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertFalse(result["sell"])
        self.assertNotEqual(result["signal"], "SELL")

    def test_cooldown_blocks_new_buy(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        strategy.last_trade_time["SOL"] = time.time()
        self.set_rsi_values(strategy, 34.0, 36.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("Pauza", result["block_reason"])

    def test_buy_is_allowed_after_120_second_cooldown(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        strategy.last_trade_time["SOL"] = time.time() - 121
        self.set_rsi_values(strategy, 34.0, 36.0)
        result = strategy.evaluate(self.SYMBOL, "15m")
        self.assertTrue(result["buy"])
        self.assertEqual(result["signal"], "BUY")

    def test_15m_filter_blocks_buy_when_15m_rsi_is_below_zone(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=True)
        response = self.make_response()
        strategy = self.make_strategy(settings, responses={"5m": response, "15m": response})
        calls = {"count": 0}

        def fake_rsi(closes):
            calls["count"] += 1
            values = [50.0] * len(closes)
            if calls["count"] == 1:
                values[-2], values[-1] = 34.0, 36.0
            else:
                values[-2], values[-1] = 33.0, 34.0
            return values

        strategy._rsi = fake_rsi
        result = strategy.evaluate(self.SYMBOL, "5m")
        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("15M RSI", result["block_reason"])

    def test_15m_filter_allows_buy_when_15m_rsi_meets_zone(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=True)
        response = self.make_response()
        strategy = self.make_strategy(settings, responses={"5m": response, "15m": response})
        calls = {"count": 0}

        def fake_rsi(closes):
            calls["count"] += 1
            values = [50.0] * len(closes)
            if calls["count"] == 1:
                values[-2], values[-1] = 34.0, 36.0
            else:
                values[-2], values[-1] = 35.0, 36.0
            return values

        strategy._rsi = fake_rsi
        result = strategy.evaluate(self.SYMBOL, "5m")
        self.assertTrue(result["buy"])
        self.assertEqual(result["signal"], "BUY")

    def test_15m_filter_blocks_buy_when_confirmed_data_is_missing(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=True)
        main_response = self.make_response()
        no_confirmed_15m = self.make_response(confirmed=False)
        strategy = self.make_strategy(settings, responses={"5m": main_response, "15m": no_confirmed_15m})
        self.set_rsi_values(strategy, 34.0, 36.0)
        result = strategy.evaluate(self.SYMBOL, "5m")
        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("15M", result["block_reason"])


if __name__ == "__main__":
    unittest.main()
