import math
import unittest

from botko_engine.backtest.engine import replay
from botko_engine.strategy.market_filter import MarketFilter, MarketFilterSettings, TrendSeries, trend_from_rows
from botko_engine.strategy.trend import (
    HmaSettings, HmaStrategy, PsarSettings, PsarStrategy, T3Settings, T3Strategy, take_profit_level,
)
from tests.test_trend import Reader, position, rows_from_closes


def wave(n=600):
    closes = [100 + 8 * math.sin(i / 9) + 0.02 * i for i in range(n)]
    return list(reversed(rows_from_closes(closes, open_candle=False)))


class TakeProfitTests(unittest.TestCase):
    def test_level(self):
        self.assertIsNone(take_profit_level(HmaSettings(), 100))
        self.assertAlmostEqual(take_profit_level(HmaSettings(take_profit_enabled=True, take_profit_pct=1.5), 100), 101.5)
        with self.assertRaises(ValueError):
            HmaSettings(take_profit_enabled=True, take_profit_pct=0.1).validate()

    def test_exit_decisions_report_take_profit(self):
        closes = [100 + 0.5 * i for i in range(80)]
        for cls, settings in ((HmaStrategy, HmaSettings), (T3Strategy, T3Settings), (PsarStrategy, PsarSettings)):
            with self.subTest(cls=cls.__name__):
                on = cls(Reader(closes), settings(take_profit_enabled=True, take_profit_pct=2.0))
                d = on.exit_decision(position(130.0, 70), "15m")
                self.assertAlmostEqual(d["live_take_profit"], 132.6)
                off = cls(Reader(closes), settings())
                self.assertIsNone(off.exit_decision(position(130.0, 70), "15m").get("live_take_profit"))

    def test_psar_uses_nearer_of_atr_and_fixed_target(self):
        closes = [100 + 0.5 * i for i in range(80)]
        s = PsarSettings(use_atr_risk=True, atr_tp_mult=50.0, take_profit_enabled=True, take_profit_pct=1.0)
        d = PsarStrategy(Reader(closes), s).exit_decision(position(130.0, 70), "15m")
        self.assertAlmostEqual(d["live_take_profit"], 131.3)

    def test_backtest_takes_profit(self):
        for cls, settings in ((HmaStrategy, HmaSettings), (T3Strategy, T3Settings)):
            with self.subTest(cls=cls.__name__):
                r = replay("AAA-USDC", wave(), cls(lambda *a: {}, settings(take_profit_enabled=True,
                                                                          take_profit_pct=1.0)),
                           "15m", keep_trades=True, fee_pct=0.0)
                tps = [t for t in r["all_trades"] if t["reason"] == "TAKE_PROFIT"]
                self.assertTrue(tps)
                for t in tps:
                    self.assertGreaterEqual(t["pct"], 0.99)


class MarketFilter4hHmaTests(unittest.TestCase):
    def test_hma_follows_direction(self):
        up = [100 + i for i in range(120)]
        down = [300 - i for i in range(120)]
        self.assertTrue(trend_from_rows(rows_from_closes(up), 50, "HMA")["up"])
        self.assertFalse(trend_from_rows(rows_from_closes(down), 50, "HMA")["up"])
        self.assertIsNone(trend_from_rows(rows_from_closes(up[:20]), 50, "HMA")["up"])

    def test_filter_check_4h_hma(self):
        down = [300 - i for i in range(120)]
        mf = MarketFilter(MarketFilterSettings(enabled=True, timeframe="4H", indicator="HMA"))
        res = mf.check(lambda inst, tf, n: {"code": "0", "data": rows_from_closes(down)})
        self.assertFalse(res["ok"])
        self.assertIn("HMA", res["reason"])
        self.assertIn("4H", MarketFilterSettings(timeframe="4H", indicator="HMA").label())
        with self.assertRaises(ValueError):
            MarketFilterSettings(indicator="SMA").validate()

    def test_trend_series_hma(self):
        rows = list(reversed(rows_from_closes([100 + i for i in range(100)] + [200 - i for i in range(100)],
                                              open_candle=False)))
        ts = TrendSeries(rows, "4H", 20, "HMA")
        self.assertEqual(ts.label(), "4H HMA")
        bar = 14_400_000
        self.assertTrue(ts.up_at(int(rows[90][0]) + bar))
        self.assertFalse(ts.up_at(int(rows[180][0]) + bar))
        self.assertEqual(TrendSeries(rows, "1H", 20).label(), "1H")


if __name__ == "__main__":
    unittest.main()


class OptimizerCandidatesTakeProfitTests(unittest.TestCase):
    def test_every_candidate_states_its_take_profit(self):
        # "POUŽIŤ" fills recommended + candidate settings: a variant without
        # take-profit must switch it OFF, exactly as it was tested.
        from botko_engine.backtest.optimizer import candidates
        for c in candidates("30m", ("HMA", "T3", "PSAR")):
            key = {"HMA": "hma", "T3": "t3", "PSAR": "sar"}[c["strategy"]] + "_take_profit_enabled"
            with self.subTest(c["id"]):
                self.assertIn(key, c["settings"])
                self.assertEqual(c["settings"][key], "zisk" in c["label"])
