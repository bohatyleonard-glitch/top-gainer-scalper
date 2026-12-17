import time
import unittest
from types import SimpleNamespace

from botko_engine.strategy.apex_612 import (
    Apex612Settings,
    Apex612Strategy,
    compute_heikin_ashi_closes,
    compute_hma_series,
    compute_tradingview_rsi_series,
    smooth_rsi_series,
)
from botko_engine.strategy.filters.fibonacci import FibonacciBuyFilter, compute_fibonacci_levels, compute_heikin_ashi_ohlc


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

    def test_mixed_price_rsi_and_default_sma_match_reference_vector(self):
        # Independent golden vector using Wilder RMA RSI and SMA(3), matching
        # the supplied APEX Python implementation and the Pine default mode.
        closes = [
            100, 102, 101, 103, 102, 104, 101, 105, 104, 106, 103,
            107, 105, 108, 104, 109, 106, 110, 105, 111, 107, 112,
        ]
        raw = compute_tradingview_rsi_series(closes, 5)
        self.assertIsNone(raw[4])
        self.assertAlmostEqual(raw[5], 75.0, places=10)
        self.assertAlmostEqual(raw[8], 61.3938919342, places=9)
        self.assertAlmostEqual(raw[15], 63.2784128108, places=9)
        self.assertAlmostEqual(raw[21], 61.3319537321, places=9)

        smoothed = smooth_rsi_series(raw, "SMA", 3)
        self.assertIsNone(smoothed[6])
        self.assertAlmostEqual(smoothed[7], 64.7064617809, places=9)
        self.assertAlmostEqual(smoothed[14], 55.9633941301, places=9)
        self.assertAlmostEqual(smoothed[21], 57.5060260674, places=9)

    def test_sma_smoothing_preserves_none_prefix(self):
        values = [None, None, 10.0, 20.0, 30.0, 40.0]
        smoothed = smooth_rsi_series(values, "SMA", 3)
        self.assertEqual(smoothed[:4], [None, None, None, None])
        self.assertEqual(smoothed[4], 20.0)
        self.assertEqual(smoothed[5], 30.0)

    def test_hma_returns_no_value_until_full_warmup_and_tracks_slope(self):
        rising = [float(i) for i in range(1, 100)]
        rising_hma = compute_hma_series(rising, 65)
        self.assertTrue(all(value is None for value in rising_hma[:71]))
        self.assertIsNotNone(rising_hma[71])
        self.assertGreater(rising_hma[-1], rising_hma[-2])

        falling = list(reversed(rising))
        falling_hma = compute_hma_series(falling, 65)
        self.assertLess(falling_hma[-1], falling_hma[-2])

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

    def test_settings_reject_non_finite_rsi_level(self):
        settings = Apex612Settings(rsi_buy1_level=float("nan"))
        with self.assertRaises(ValueError):
            settings.validate()

    def test_settings_reject_rsi_level_outside_range(self):
        settings = Apex612Settings(rsi_sell_level=101.0)
        with self.assertRaises(ValueError):
            settings.validate()

    def test_settings_reject_non_finite_cooldown(self):
        settings = Apex612Settings(reentry_cooldown_sec=float("inf"))
        with self.assertRaises(ValueError):
            settings.validate()

    def test_settings_reject_negative_cooldown(self):
        settings = Apex612Settings(reentry_cooldown_sec=-1.0)
        with self.assertRaises(ValueError):
            settings.validate()

    def test_fibonacci_pivot_levels_are_computed_from_confirmed_swings(self):
        candles = [
            ["0", "5", "6", "4", "5", "0", "0", "0", "1"],
            ["1", "9", "10", "8", "9", "0", "0", "0", "1"],
            ["2", "6", "7", "5", "6", "0", "0", "0", "1"],
            ["3", "4", "6", "3", "4", "0", "0", "0", "1"],
            ["4", "5", "6", "4", "5", "0", "0", "0", "1"],
            ["5", "6", "6", "5", "6", "0", "0", "0", "1"],
            ["6", "5", "6", "4", "6", "0", "0", "0", "1"],
        ]
        levels = compute_fibonacci_levels(candles, pivot_len=1)
        self.assertIsNotNone(levels)
        self.assertAlmostEqual(levels["0.786"], 4.498)

    def test_fibonacci_filter_requires_close_strictly_above_selected_line(self):
        candles = [
            ["0", "5", "6", "4", "5", "0", "0", "0", "1"],
            ["1", "9", "10", "8", "9", "0", "0", "0", "1"],
            ["2", "6", "7", "5", "6", "0", "0", "0", "1"],
            ["3", "4", "6", "3", "4", "0", "0", "0", "1"],
            ["4", "5", "6", "4", "5", "0", "0", "0", "1"],
            ["5", "6", "7", "5", "6", "0", "0", "0", "1"],
            ["6", "5", "6", "4", "6", "0", "0", "0", "1"],
        ]
        fib = FibonacciBuyFilter()
        line = compute_fibonacci_levels(candles, 1)["0.786"]
        self.assertTrue(fib.evaluate(candles, line + 0.01, pivot_len=1).allowed)
        self.assertFalse(fib.evaluate(candles, line, pivot_len=1).allowed)
        self.assertFalse(fib.evaluate(candles, line - 0.01, pivot_len=1).allowed)

    def test_fibonacci_filter_fails_closed_when_pivots_are_unavailable(self):
        candles = [["0", "5", "6", "4", "5", "0", "0", "0", "1"]]
        result = FibonacciBuyFilter().evaluate(candles, 100.0, pivot_len=2)
        self.assertFalse(result.allowed)
        self.assertFalse(result.available)


    def test_fibonacci_preserves_pine_formula_when_latest_pivot_high_is_below_low(self):
        candles = [
            ["0", "7", "8", "6", "7", "0", "0", "0", "1"],
            ["1", "9.5", "10", "9", "9.5", "0", "0", "0", "1"],
            ["2", "8.5", "9", "8", "8.5", "0", "0", "0", "1"],
            ["3", "12.8", "13", "12.5", "12.8", "0", "0", "0", "1"],
            ["4", "12.8", "13.5", "12", "12.8", "0", "0", "0", "1"],
            ["5", "13.5", "14", "13", "13.5", "0", "0", "0", "1"],
        ]
        levels = compute_fibonacci_levels(candles, pivot_len=1)
        self.assertIsNotNone(levels)
        self.assertAlmostEqual(levels["0.50"], 11.0)
        self.assertAlmostEqual(levels["0.618"], 11.236)
        self.assertAlmostEqual(levels["0.786"], 11.572)
        self.assertAlmostEqual(levels["1.272"], 9.456)

    def test_fibonacci_keeps_zero_span_pine_arithmetic(self):
        candles = [
            ["0", "7", "8", "6", "7", "0", "0", "0", "1"],
            ["1", "8", "9", "7", "8", "0", "0", "0", "1"],
            ["2", "9.5", "10", "9", "9.5", "0", "0", "0", "1"],
            ["3", "8.5", "9", "8", "8.5", "0", "0", "0", "1"],
            ["4", "9", "9.5", "8.5", "9", "0", "0", "0", "1"],
            ["5", "11.5", "12", "11", "11.5", "0", "0", "0", "1"],
            ["6", "10.8", "11", "10.5", "10.8", "0", "0", "0", "1"],
            ["7", "11", "12", "10", "11", "0", "0", "0", "1"],
            ["8", "12", "13", "11", "12", "0", "0", "0", "1"],
            ["9", "13", "14", "12", "13", "0", "0", "0", "1"],
        ]
        levels = compute_fibonacci_levels(candles, pivot_len=2)
        self.assertIsNotNone(levels)
        for value in levels.values():
            self.assertAlmostEqual(value, 10.0)

    def test_heikin_ashi_ohlc_is_used_for_fibonacci_pivots(self):
        candles = [
            ["0", "10", "12", "8", "10", "0", "0", "0", "1"],
            ["1", "12", "15", "11", "14", "0", "0", "0", "1"],
            ["2", "11", "13", "9", "10", "0", "0", "0", "1"],
        ]
        ha = compute_heikin_ashi_ohlc(candles)
        self.assertEqual(len(ha), len(candles))
        for index, row in enumerate(ha):
            self.assertGreaterEqual(float(row[2]), float(row[3]))
            expected_close = sum(float(candles[index][i]) for i in (1, 2, 3, 4)) / 4.0
            self.assertAlmostEqual(float(row[4]), expected_close)
        self.assertNotEqual(float(ha[1][1]), float(candles[1][1]))

    def test_strategy_clock_can_be_controlled_for_deterministic_replay(self):
        now = {"value": 1_700_000_000.0}
        strategy = Apex612Strategy(
            lambda symbol, tf, limit: self.make_response(),
            Apex612Settings(rsi_15m_filter_enabled=False),
            clock=lambda: now["value"],
        )
        strategy.mark_buy(self.SYMBOL, "1700000000000")
        self.assertEqual(strategy.last_trade_time["SOL"], 1_700_000_000.0)
        now["value"] += 123
        strategy.mark_sell(self.SYMBOL, "1700000900000")
        self.assertEqual(strategy.last_trade_time["SOL"], 1_700_000_123.0)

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
            close = 100 + i * 0.1
            high = max(101.0, close + 1.0)
            low = min(99.0, close - 1.0)
            chronological.append([str(1_700_000_000_000 + i * 900_000), "100", str(high), str(low), str(close), "10", "1000", "0", confirm])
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

    def test_malformed_ohlc_data_fails_closed_without_rsi_signal(self):
        response = self.make_response()
        response["data"][10][4] = "not-a-price"
        strategy = self.make_strategy(response=response)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertEqual(result["signal"], "NO_DATA")
        self.assertFalse(result["buy"])
        self.assertFalse(result["sell"])

    def test_duplicate_candle_timestamps_fail_closed(self):
        response = self.make_response()
        response["data"][10][0] = response["data"][11][0]
        strategy = self.make_strategy(response=response)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertEqual(result["signal"], "NO_DATA")
        self.assertFalse(result["buy"])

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
        response["data"][0][2] = "10000"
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

    def test_hma_rising_allows_rsi_buy(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, hma_enabled=True, hma_period=5)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 34.0, 36.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertTrue(result["buy"])
        self.assertTrue(result["hma_rising"])

    def test_hma_falling_blocks_rsi_buy(self):
        chronological = []
        for i in range(40):
            close = 140.0 - i * 0.1
            chronological.append([str(1_700_000_000_000 + i * 900_000), str(close),
                                  str(close + 1.0), str(close - 1.0), str(close),
                                  "10", "1000", "0", "1"])
        response = {"code": "0", "data": list(reversed(chronological))}
        settings = Apex612Settings(rsi_15m_filter_enabled=False, hma_enabled=True, hma_period=5)
        strategy = self.make_strategy(settings, response=response)
        self.set_rsi_values(strategy, 34.0, 36.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("HMA 5", result["block_reason"])
        self.assertFalse(result["hma_rising"])

    def test_hma_enabled_fails_closed_when_history_is_too_short(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, hma_enabled=True, hma_period=65)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 34.0, 36.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("nedostatok dát", result["block_reason"])

    def test_enabled_fibonacci_filter_blocks_rsi_buy_below_selected_line(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, fib_filter_enabled=True)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 39.0, 41.0)
        strategy.fibonacci_filter.evaluate = lambda *args, **kwargs: SimpleNamespace(
            allowed=False, reason="Cena uzavretej sviečky nie je nad zvolenou Fibonacci hladinou.",
            selected_level="0.786", level_price=101.0, signal_price=100.0,
        )

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("Fibonacci filter", result["block_reason"])
        self.assertEqual(result["buy_zone"], "BUY2 (40)")

    def test_disabled_fibonacci_filter_does_not_block_rsi_buy(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, fib_filter_enabled=False)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 39.0, 41.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertTrue(result["buy"])
        self.assertEqual(result["buy_zone"], "BUY2 (40)")

    def test_price_crossing_fib_without_new_rsi_signal_does_not_buy(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, fib_filter_enabled=True)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 40.5, 41.0)
        strategy.fibonacci_filter.evaluate = lambda *args, **kwargs: SimpleNamespace(
            allowed=True, reason="Cena nad Fib.", selected_level="0.786",
            level_price=99.0, signal_price=100.0,
        )

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertFalse(result["buy"])
        self.assertNotEqual(result["signal"], "BUY")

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

    def test_post_sell_cannot_reenter_on_same_confirmed_candle_after_cooldown(self):
        settings = Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=120)
        strategy = self.make_strategy(settings)
        self.set_rsi_values(strategy, 34.0, 36.0)
        first = strategy.evaluate(self.SYMBOL, "15m")
        sell_candle = first["signal_candle_ts"]

        strategy.mark_sell(self.SYMBOL, sell_candle)
        strategy.last_trade_time["SOL"] = time.time() - 121
        self.set_rsi_values(strategy, 34.0, 36.0)

        result = strategy.evaluate(self.SYMBOL, "15m")

        self.assertFalse(result["buy"])
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("novú potvrdenú sviečku", result["block_reason"])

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


    def test_15m_filter_uses_confirmed_candles_when_fibonacci_forces_confirmation(self):
        settings = Apex612Settings(
            rsi_only_confirmed=False,
            rsi_15m_filter_enabled=True,
            fib_filter_enabled=True,
        )
        response = self.make_response(newest_confirmed=False)
        strategy = self.make_strategy(settings, responses={"5m": response, "15m": response})
        lengths = []

        def fake_rsi(closes):
            lengths.append(len(closes))
            values = [50.0] * len(closes)
            if len(lengths) == 1:
                values[-2], values[-1] = 34.0, 36.0
            else:
                values[-2], values[-1] = 35.0, 36.0
            return values

        strategy._rsi = fake_rsi
        strategy.fibonacci_filter.evaluate = lambda *args, **kwargs: SimpleNamespace(
            allowed=True, reason="Cena nad Fib.", selected_level="0.786",
            level_price=99.0, signal_price=100.0,
        )

        result = strategy.evaluate(self.SYMBOL, "5m")

        self.assertEqual(lengths, [39, 39])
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
