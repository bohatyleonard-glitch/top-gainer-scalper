import math
import unittest

from botko_engine.backtest.engine import replay
from botko_engine.strategy import chop_filter
from botko_engine.strategy.chop_filter import AdxSeries, ChopFilterSettings, adx_from_rows
from botko_engine.strategy.indicators import adx
from botko_engine.strategy.trend import HmaSettings, HmaStrategy
from tests.test_optimizer import series
from tests.test_trend import rows_from_closes

TREND = [100 + 1.0 * i for i in range(120)]
SIDEWAYS = [100 + 3 * math.sin(i / 2) for i in range(120)]


class AdxTests(unittest.TestCase):
    def test_trend_is_strong_sideways_is_weak(self):
        def last(closes):
            return adx([c + 0.3 for c in closes], [c - 0.3 for c in closes], closes, 14)[-1]
        self.assertGreater(last(TREND), 40)
        self.assertLess(last(SIDEWAYS), 20)
        self.assertIsNone(adx([1.0] * 10, [1.0] * 10, [1.0] * 10, 14)[-1])

    def test_rows_need_enough_closed_candles(self):
        self.assertIsNone(adx_from_rows(rows_from_closes(TREND[:30]), 14)["adx"])
        self.assertGreater(adx_from_rows(rows_from_closes(TREND), 14)["adx"], 40)


class CheckTests(unittest.TestCase):
    def reader(self, closes):
        return lambda inst, tf, n: {"code": "0", "data": rows_from_closes(closes)}

    def test_disabled_never_blocks(self):
        self.assertTrue(chop_filter.check(ChopFilterSettings(), self.reader(SIDEWAYS), "A-USDC", "30m")["ok"])

    def test_sideways_blocks_trend_passes(self):
        s = ChopFilterSettings(enabled=True)
        res = chop_filter.check(s, self.reader(SIDEWAYS), "A-USDC", "30m")
        self.assertFalse(res["ok"])
        self.assertIn("píle", res["reason"])
        self.assertTrue(chop_filter.check(s, self.reader(TREND), "A-USDC", "30m")["ok"])

    def test_missing_data_blocks(self):
        s = ChopFilterSettings(enabled=True)
        self.assertFalse(chop_filter.check(s, lambda *a: {"code": "50011", "data": []}, "A-USDC", "30m")["ok"])

        def broken(*a):
            raise RuntimeError("down")
        self.assertFalse(chop_filter.check(s, broken, "A-USDC", "30m")["ok"])

    def test_validation(self):
        for bad in (ChopFilterSettings(length=3), ChopFilterSettings(min_adx=70)):
            with self.assertRaises(ValueError):
                bad.validate()
        self.assertEqual(ChopFilterSettings().label(), "ADX 14 aspoň 20")

    def test_series_uses_last_closed_candle(self):
        rows = list(reversed(rows_from_closes(SIDEWAYS + TREND, open_candle=False)))
        s = AdxSeries(rows, "15m", 14)
        bar = 900_000
        self.assertIsNone(s.at(int(rows[0][0])))
        self.assertLess(s.at(int(rows[110][0]) + bar), 20)
        self.assertGreater(s.at(int(rows[-1][0]) + bar), 20)


class ReplayTests(unittest.TestCase):
    def test_chop_filter_only_removes_buys(self):
        data = series(600, 3)
        strategy = lambda: HmaStrategy(lambda *a: {}, HmaSettings())
        free = replay("A-USDC", data, strategy(), "30m", keep_trades=True)
        strict = replay("A-USDC", data, strategy(), "30m", keep_trades=True,
                        chop_filter=ChopFilterSettings(enabled=True, min_adx=60))
        self.assertGreater(len(free["all_trades"]), 0)
        self.assertEqual(len(strict["all_trades"]), 0)


class ProfileTests(unittest.TestCase):
    def test_profile_fields(self):
        from botko_engine.trading.strategy_profile import StrategyProfile
        p = StrategyProfile()
        self.assertFalse(p.cf_enabled)
        cf = p.chop_filter_settings()
        self.assertEqual((cf.enabled, cf.length, float(cf.min_adx)), (False, 14, 20.0))


class OptimizerChopTests(unittest.TestCase):
    def test_every_row_also_scored_with_chop_filter(self):
        from botko_engine.backtest.optimizer import VARIANTS, optimize
        data = {"A-USDC": series(420, 1, 0.001), "B-USDC": series(420, 2, -0.001)}
        chop = {p: AdxSeries(rows, "30m", 14) for p, rows in data.items()}
        out = optimize(data, "30m", strategies=("HMA",), chop=chop)
        rows = out["candidates"]
        self.assertEqual(len(rows), 2 * len(VARIANTS["HMA"]))
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            if r["chop_filter"]:
                base = by_id[r["id"][:-len("|chop")]]
                self.assertLessEqual(r["trades"], base["trades"])
                self.assertTrue(r["settings"]["cf_enabled"])
                self.assertEqual(r["settings"]["cf_min_adx"], "20")
                self.assertIn("poistka proti píle", r["label"])
            else:
                self.assertFalse(r["settings"]["cf_enabled"])


class BacktestKeepsTestedProfileTests(unittest.TestCase):
    def test_state_carries_profile(self):
        from unittest import mock
        from botko_engine.backtest.service import BacktestService
        svc = BacktestService(object())
        with mock.patch("threading.Thread"):
            st = svc.start(pairs=["A-USDC"], timeframe="30m", bar="30m", days=3, factories={}, exit_settings=None,
                           fee_pct=0.1, profile={"strategy": "T3", "mf_enabled": True})
        self.assertEqual(st["profile"]["strategy"], "T3")
