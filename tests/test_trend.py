import unittest
from types import SimpleNamespace

from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy
from botko_engine.strategy.indicators import atr, hma, psar, rma, t3, wma
from botko_engine.strategy.trend import HmaSettings, HmaStrategy, PsarSettings, PsarStrategy, hma_state
from botko_engine.trading.strategy_profile import StrategyProfile

TF = 900_000
T0 = 1_797_000_000_000


def rows_from_closes(closes, *, open_candle=True, spread=0.2):
    """OKX rows (newest first). Each candle opens at the previous close."""
    rows = []
    prev = closes[0]
    for i, close in enumerate(closes):
        high, low = max(prev, close) + spread, min(prev, close) - spread
        rows.append([str(T0 + i * TF), str(prev), str(high), str(low), str(close), "10", "0", "0", "1"])
        prev = close
    if open_candle:
        rows.append([str(T0 + len(closes) * TF), str(prev), str(prev), str(prev), str(prev), "1", "0", "0", "0"])
    return list(reversed(rows))


class Reader:
    def __init__(self, closes):
        self.closes = list(closes)

    def __call__(self, inst, bar, limit):
        return {"code": "0", "data": rows_from_closes(self.closes)}


def v_shape(down=40, up=40, start=100.0, step=0.5):
    return [start - step * i for i in range(down)] + [start - step * down + step * i for i in range(1, up + 1)]


def position(entry, opened_index):
    return SimpleNamespace(instrument="BTC-USDC", average_entry_price=entry,
                           opened_at_ms=T0 + opened_index * TF + 1)


class IndicatorTests(unittest.TestCase):
    def test_wma_weights_newest_most(self):
        self.assertEqual(wma([1.0, 2.0, 3.0], 3)[-1], (1 + 4 + 9) / 6)
        self.assertIsNone(wma([1.0, 2.0], 3)[-1])

    def test_hma_tracks_linear_trend_direction(self):
        up = hma([float(i) for i in range(60)], 24)
        self.assertTrue(all(b > a for a, b in zip(up[-20:], up[-19:])))
        with self.assertRaises(ValueError):
            hma([1.0] * 10, 1)

    def test_rma_and_atr_seeded_with_sma(self):
        self.assertEqual(rma([1.0, 2.0, 3.0, 4.0], 3)[2], 2.0)
        self.assertEqual(rma([1.0, 2.0, 3.0, 4.0], 3)[3], (2.0 * 2 + 4.0) / 3)
        self.assertEqual(atr([2, 3, 4], [1, 1, 1], [1.5, 2, 3], 2)[1], 1.5)

    def test_psar_below_price_in_uptrend_and_flips_in_downtrend(self):
        closes = v_shape()
        highs = [c + 0.3 for c in closes]
        lows = [c - 0.3 for c in closes]
        sar = psar(highs, lows, closes, 0.02, 0.02, 0.2)
        self.assertGreater(sar[35], closes[35])       # falling: SAR above price
        self.assertLess(sar[-1], closes[-1])          # rising: SAR below price
        self.assertTrue(all(sar[i] <= lows[i - 1] for i in range(60, len(closes))))

    def test_t3_follows_trend(self):
        series = t3([float(i) for i in range(80)], 5, 0.7)
        self.assertGreater(series[-1], series[-2])


class PsarStrategyTests(unittest.TestCase):
    def test_buy_only_on_the_candle_where_sar_turns_blue(self):
        closes = v_shape()
        strategy = PsarStrategy(Reader(closes))
        bull = None
        for n in range(32, len(closes) + 1):
            strategy.candle_reader = Reader(closes[:n])
            result = strategy.evaluate("BTC-USDC", "15m")
            if result["signal"] == "BUY":
                bull = n
                self.assertTrue(result["sar_bull"])
                self.assertTrue(result["sar_turned"])
                break
        self.assertIsNotNone(bull, "SAR never turned blue on a V-shaped market")
        strategy.candle_reader = Reader(closes[:bull + 1])
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["signal"], "WAIT")  # still blue, no new turn

    def test_t3_filter_blocks_the_buy(self):
        closes = v_shape(150, 40, start=200.0)  # T3 slow 20 needs 90 candles
        strategy = PsarStrategy(Reader(closes), PsarSettings(t3_filter=True, t3_fast_len=3, t3_slow_len=20))
        signals = []
        for n in range(140, len(closes) + 1):
            strategy.candle_reader = Reader(closes[:n])
            signals.append(strategy.evaluate("BTC-USDC", "15m"))
        turned = [r for r in signals if r.get("sar_turned")]
        self.assertTrue(turned)
        self.assertEqual(turned[0]["signal"], "BLOCKED")
        self.assertIn("T3", turned[0]["block_reason"])

    def test_open_position_shows_hold_and_never_buys(self):
        strategy = PsarStrategy(Reader(v_shape()))
        strategy.mark_buy("BTC-USDC")
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["signal"], "HOLD")

    def test_exit_on_red_sar_after_fill(self):
        closes = [100 + 0.5 * i for i in range(50)] + [125 - 1.0 * i for i in range(1, 8)]
        strategy = PsarStrategy(Reader(closes), PsarSettings(stop_loss_enabled=False))
        decision = strategy.exit_decision(position(120.0, 45), "15m")
        self.assertEqual(decision["reason"], "SAR_RED")
        strategy.settings.exit_on_red = False
        strategy.settings.stop_loss_enabled = True
        hold = strategy.exit_decision(position(120.0, 45), "15m")
        self.assertEqual(hold["reason"], "")
        self.assertAlmostEqual(hold["live_stop"], 117.6)

    def test_fixed_stop_loss_and_atr_levels(self):
        closes = [100 + 0.5 * i for i in range(50)] + [120.0]
        strategy = PsarStrategy(Reader(closes), PsarSettings(use_atr_risk=True, stop_loss_pct=2.0))
        decision = strategy.exit_decision(position(124.0, 49), "15m")
        self.assertEqual(decision["reason"], "STOP_LOSS")      # 120 <= 124 * 0.98
        decision = strategy.exit_decision(position(119.0, 49), "15m")
        detail = decision["detail"]
        self.assertLess(detail["atr_stop"], 119.0)
        self.assertGreater(decision["live_take_profit"], 119.0)
        self.assertEqual(decision["live_stop"], max(detail["atr_stop"], 119.0 * 0.98))

    def test_settings_require_some_protection(self):
        with self.assertRaises(ValueError):
            PsarSettings(exit_on_red=False, stop_loss_enabled=False, use_atr_risk=False).validate()


class HmaStrategyTests(unittest.TestCase):
    def test_buy_when_hma_turns_green_then_wait(self):
        closes = v_shape(60, 40)
        strategy = HmaStrategy(Reader(closes))
        turn = None
        for n in range(60, len(closes) + 1):
            strategy.candle_reader = Reader(closes[:n])
            result = strategy.evaluate("BTC-USDC", "15m")
            if result["signal"] == "BUY":
                turn = n
                self.assertTrue(result["hma_rising"])
                break
            self.assertEqual(result["signal"], "WAIT")
        self.assertIsNotNone(turn)
        strategy.candle_reader = Reader(closes[:turn + 1])
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["signal"], "WAIT")

    def test_exit_when_hma_turns_red_after_fill(self):
        closes = [100 + 0.5 * i for i in range(80)] + [139.5 - 1.5 * i for i in range(1, 10)]
        strategy = HmaStrategy(Reader(closes), HmaSettings(stop_loss_enabled=False))
        self.assertEqual(strategy.exit_decision(position(135.0, 75), "15m")["reason"], "HMA_RED")
        rising = [100 + 0.5 * i for i in range(80)]
        strategy.candle_reader = Reader(rising)
        self.assertEqual(strategy.exit_decision(position(135.0, 75), "15m")["reason"], "")

    def test_hma_state_detects_turns(self):
        closes = v_shape(60, 40)
        candles = [{"open": c, "high": c, "low": c, "close": c} for c in closes]
        self.assertTrue(hma_state(candles, 24)["rising"])
        self.assertFalse(hma_state(candles[:55], 24)["rising"])


class ApexHmaFilterTests(unittest.TestCase):
    def make(self, closes, enabled=True):
        strategy = Apex612Strategy(Reader(closes), Apex612Settings(
            rsi_15m_filter_enabled=False, reentry_cooldown_sec=0, hma_filter_enabled=enabled))
        strategy._rsi = lambda values: [50.0] * (len(values) - 2) + [34.0, 36.0]   # crosses zone 35
        return strategy

    def test_red_hma_blocks_rsi_buy(self):
        result = self.make([100 - 0.5 * i for i in range(80)]).evaluate("BTC-USDC", "15m")
        self.assertEqual(result["signal"], "BLOCKED")
        self.assertIn("HMA je červená", result["block_reason"])
        self.assertFalse(result["hma_rising"])

    def test_green_hma_allows_rsi_buy(self):
        result = self.make([100 + 0.5 * i for i in range(80)]).evaluate("BTC-USDC", "15m")
        self.assertEqual(result["signal"], "BUY")
        self.assertTrue(result["hma_rising"])

    def test_filter_off_ignores_hma(self):
        result = self.make([100 - 0.5 * i for i in range(80)], enabled=False).evaluate("BTC-USDC", "15m")
        self.assertEqual(result["signal"], "BUY")


class ProfileTests(unittest.TestCase):
    def test_defaults_and_mapping(self):
        profile = StrategyProfile.from_dict({"strategy": "PSAR", "sar_start": "0.02", "sar_maximum": "0.2",
                                             "hma_len": "30", "hma_source": "HLC3"})
        self.assertEqual(profile.psar_settings().start, 0.02)
        self.assertEqual(profile.hma_settings().length, 30)
        self.assertEqual(profile.hma_settings().src, "hlc3")
        self.assertTrue(profile.apex_settings().hma_filter_enabled)
        self.assertEqual(profile.apex_settings().hma_filter_len, 24)

    def test_invalid_values_rejected(self):
        for bad in ({"sar_maximum": "0.01", "sar_start": "0.05"},
                    {"sar_exit_on_red": False, "sar_stop_loss_enabled": False},
                    {"hma_exit_on_red": False, "hma_exit_live": False, "hma_stop_loss_enabled": False},
                    {"hma_len": "1"}, {"hma_source": "volume"}, {"strategy": "MAGIC"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                StrategyProfile.from_dict(bad)


if __name__ == "__main__":
    unittest.main()


class NoRebuyOnSellCandleTests(unittest.TestCase):
    def test_apex_does_not_rebuy_the_crossing_that_existed_before_a_manual_sell(self):
        closes = [100 + 0.5 * i for i in range(80)]
        strategy = Apex612Strategy(Reader(closes), Apex612Settings(
            rsi_15m_filter_enabled=False, reentry_cooldown_sec=0))
        strategy._rsi = lambda values: [50.0] * (len(values) - 2) + [51.0, 55.0]   # crosses BUY3 52
        first = strategy.evaluate("BTC-USDC", "15m")
        self.assertEqual(first["signal"], "BUY")
        strategy.mark_buy("BTC-USDC", first["signal_candle_ts"])
        strategy.mark_sell("BTC-USDC")                      # manual sell: no candle given
        again = strategy.evaluate("BTC-USDC", "15m")        # same closed candle, still "crossing"
        self.assertEqual(again["signal"], "BLOCKED")
        # A new candle that dips below and crosses again may buy.
        strategy.candle_reader = Reader(closes + [140.0])
        strategy._rsi = lambda values: [50.0] * (len(values) - 2) + [50.0, 53.0]
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["signal"], "BUY")

    def test_trend_strategy_blocks_buy_on_or_before_sell_candle(self):
        closes = v_shape()
        strategy = PsarStrategy(Reader(closes))
        n = next(n for n in range(32, len(closes) + 1)
                 if (setattr(strategy, "candle_reader", Reader(closes[:n])) or True)
                 and strategy.evaluate("BTC-USDC", "15m")["signal"] == "BUY")
        strategy.mark_buy("BTC-USDC")
        strategy.mark_sell("BTC-USDC")                      # manual sell on the signal candle
        strategy.candle_reader = Reader(closes[:n])
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["signal"], "BLOCKED")
