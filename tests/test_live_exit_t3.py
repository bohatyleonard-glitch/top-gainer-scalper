import unittest
from types import SimpleNamespace

from botko_engine.backtest.engine import replay
from botko_engine.strategy.indicators import hma, parse_okx_candles, source
from botko_engine.strategy.trend import (
    HmaSettings, HmaStrategy, T3Settings, T3Strategy, extend_chart, heikin_ashi, live_exit_price,
)
from botko_engine.trading.strategy_profile import StrategyProfile
from tests.test_trend import T0, TF, Reader, position, rows_from_closes, v_shape


def wave(n=600):
    import math
    closes = [100 + 8 * math.sin(i / 9) + 0.02 * i for i in range(n)]
    return list(reversed(rows_from_closes(closes, open_candle=False)))


class LiveExitPriceTests(unittest.TestCase):
    def _check(self, candle_type):
        closes = [100 + 0.5 * i for i in range(80)]
        real = [c for c in parse_okx_candles(rows_from_closes(closes)) if c["confirm"] == "1"]
        chart = heikin_ashi(real) if candle_type == "heikin_ashi" else real

        def score(c):
            s = hma(source(c, "close"), 24)
            return s[-1] - s[-2]
        p = live_exit_price(chart, real[-1]["close"], candle_type, score)
        self.assertIsNotNone(p)
        self.assertLess(p, real[-1]["close"])                # rising market: price has to fall first
        self.assertGreaterEqual(score(extend_chart(chart, real[-1]["close"], p * 1.0005, candle_type)), 0)
        self.assertLess(score(extend_chart(chart, real[-1]["close"], p * 0.9995, candle_type)), 0)

    def test_normal_candles(self):
        self._check("normal")

    def test_heikin_ashi_candles(self):
        self._check("heikin_ashi")


class HmaLiveExitTests(unittest.TestCase):
    def test_exit_decision_gives_live_level_even_before_a_candle_closed(self):
        closes = [100 + 0.5 * i for i in range(80)]
        strategy = HmaStrategy(Reader(closes), HmaSettings(stop_loss_enabled=False))
        d = strategy.exit_decision(position(139.0, 79), "15m")   # bought on the forming candle
        self.assertEqual(d["reason"], "")
        self.assertEqual(d["live_exit_reason"], "HMA_RED_LIVE")
        self.assertLess(d["live_exit_below"], closes[-1])
        off = HmaStrategy(Reader(closes), HmaSettings(stop_loss_enabled=False, exit_live=False))
        self.assertIsNone(off.exit_decision(position(139.0, 79), "15m")["live_exit_below"])

    def test_backtest_sells_on_live_red(self):
        for ct in ("normal", "heikin_ashi"):
            r = replay("AAA-USDC", wave(), HmaStrategy(lambda *a: {}, HmaSettings(candle_type=ct)), "15m",
                       keep_trades=True)
            self.assertGreater(r["trades"], 3)
            self.assertIn("HMA_RED_LIVE", {t["reason"] for t in r["all_trades"]})

    def test_new_cycle_needed_after_sale(self):
        closes = v_shape(60, 40)
        strategy = HmaStrategy(Reader(closes))
        n = next(n for n in range(60, len(closes) + 1)
                 if (setattr(strategy, "candle_reader", Reader(closes[:n])) or True)
                 and strategy.evaluate("BTC-USDC", "15m")["signal"] == "BUY")
        strategy.mark_buy("BTC-USDC")
        self.assertEqual(strategy.evaluate("BTC-USDC", "15m")["block_reason"], "Token už je nakúpený")
        strategy.mark_sell("BTC-USDC")                     # e.g. sold on the live candle
        for m in range(n, len(closes) + 1):                # HMA still green: no new buy
            strategy.candle_reader = Reader(closes[:m])
            self.assertFalse(strategy.evaluate("BTC-USDC", "15m")["buy"])


class T3StrategyTests(unittest.TestCase):
    def test_buy_on_turn_to_blue_only(self):
        for signal in ("FILL", "FAST"):
            closes = v_shape(90, 40)
            strategy = T3Strategy(Reader(closes), T3Settings(signal=signal))
            buys = []
            for n in range(80, len(closes) + 1):
                strategy.candle_reader = Reader(closes[:n])
                if strategy.evaluate("BTC-USDC", "15m")["signal"] == "BUY":
                    buys.append(n)
            self.assertEqual(len(buys), 1, signal)

    def test_exit_on_red_and_live_level(self):
        closes = [100 + 0.5 * i for i in range(80)] + [139.5 - 1.5 * i for i in range(1, 10)]
        strategy = T3Strategy(Reader(closes), T3Settings(stop_loss_enabled=False))
        self.assertEqual(strategy.exit_decision(position(135.0, 75), "15m")["reason"], "T3_RED")
        rising = [100 + 0.5 * i for i in range(80)]
        strategy.candle_reader = Reader(rising)
        d = strategy.exit_decision(position(135.0, 75), "15m")
        self.assertEqual(d["reason"], "")
        self.assertLess(d["live_exit_below"], rising[-1])
        self.assertEqual(d["live_exit_reason"], "T3_RED_LIVE")

    def test_backtest_both_candle_types(self):
        for ct in ("normal", "heikin_ashi"):
            r = replay("AAA-USDC", wave(), T3Strategy(lambda *a: {}, T3Settings(candle_type=ct)), "15m")
            self.assertGreater(r["trades"], 3)

    def test_profile_mapping_and_validation(self):
        base = StrategyProfile.from_dict({"instruments": ["BTC-USDC"]})
        p = StrategyProfile.from_dict({"strategy": "T3", "t3_signal": "fast", "t3_candle_type": "heikin_ashi"},
                                      base=base)
        st = p.t3_settings()
        self.assertEqual((st.signal, st.candle_type, st.exit_live), ("FAST", "heikin_ashi", True))
        for bad in ({"t3_signal": "X"}, {"t3_fast_len": 9, "t3_slow_len": 8},
                    {"t3_exit_on_red": False, "t3_exit_live": False, "t3_stop_loss_enabled": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                StrategyProfile.from_dict(bad, base=base)


class AutoTraderLiveExitTests(unittest.TestCase):
    def test_live_exit_reason_used_when_bid_below_level(self):
        from decimal import Decimal
        from botko_engine.trading.autotrader import AutoTrader
        fake = SimpleNamespace(
            strategy=SimpleNamespace(exit_decision=lambda pos, tf: {
                "reason": "", "candle_ts": "1", "live_stop": 90.0, "live_exit_below": 99.0,
                "live_exit_reason": "HMA_RED_LIVE"}),
            config=SimpleNamespace(timeframe="15m"),
            _book=lambda inst, execution=False: {"bid": Decimal("98.5")})
        pos = SimpleNamespace(instrument="BTC-USDC")
        self.assertEqual(AutoTrader._exit_reason(fake, pos, None), ("HMA_RED_LIVE", "1"))
        fake._book = lambda inst, execution=False: {"bid": Decimal("100")}
        self.assertEqual(AutoTrader._exit_reason(fake, pos, None), ("", ""))


if __name__ == "__main__":
    unittest.main()
