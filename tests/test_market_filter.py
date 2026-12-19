import unittest

from botko_engine.backtest.engine import replay
from botko_engine.backtest.optimizer import optimize
from botko_engine.strategy.market_filter import MarketFilter, MarketFilterSettings, TrendSeries

H1 = 3_600_000
TF = 1_800_000


def rows(n, start, step, ms, t0=0):
    out = []
    for i in range(n):
        c = start + step * i
        out.append([str(t0 + i * ms), str(c), str(c + 0.5), str(c - 0.5), str(c), "1", "1", "1", "1"])
    return out


class MarketFilterTests(unittest.TestCase):
    def reader_for(self, data):
        return lambda inst, bar, limit: {"code": "0", "data": list(reversed(data))}

    def test_disabled_is_always_ok(self):
        self.assertTrue(MarketFilter().check(lambda *a: {})["ok"])

    def test_up_down_and_missing(self):
        up = MarketFilter(MarketFilterSettings(enabled=True), cache_sec=0)
        self.assertTrue(up.check(self.reader_for(rows(120, 100, 1, H1)))["ok"])
        down = up.check(self.reader_for(rows(120, 300, -1, H1)))
        self.assertFalse(down["ok"])
        self.assertIn("pod EMA 50", down["reason"])
        missing = up.check(self.reader_for(rows(20, 100, 1, H1)))
        self.assertFalse(missing["ok"])           # no data = do not buy

    def test_trend_series_has_no_look_ahead(self):
        data = rows(120, 100, 1, H1)
        data[-1][4] = "1"                          # last candle crashes
        ts = TrendSeries(data, "1H", 50)
        last_close = int(data[-1][0]) + H1
        self.assertTrue(ts.up_at(last_close - 1))  # last candle not closed yet
        self.assertFalse(ts.up_at(last_close))

    def test_replay_blocks_buys_while_btc_falls(self):
        from botko_engine.strategy.trend import HmaStrategy
        import math
        chart = []
        for i in range(500):
            c = 100 + 5 * math.sin(i / 8)
            chart.append([str(i * TF), str(c), str(c + 0.3), str(c - 0.3), str(c), "1", "1", "1"])
        btc_down = rows(400, 500, -1, H1)
        free = replay("A-USDC", chart, HmaStrategy(lambda *a: {}), "30m")
        self.assertGreater(free["trades"], 0)
        mf = MarketFilter(MarketFilterSettings(enabled=True), cache_sec=0)
        blocked = replay("A-USDC", chart, HmaStrategy(lambda *a: {}), "30m",
                         feeds={("BTC-USDC", "1h"): btc_down}, market_filter=mf)
        self.assertEqual(blocked["trades"], 0)
        self.assertGreater(blocked["filtered_buys"], 0)

    def test_optimizer_adds_filtered_rows(self):
        import math
        chart = []
        for i in range(420):
            c = 100 + 5 * math.sin(i / 8)
            chart.append([str(i * TF), str(c), str(c + 0.3), str(c - 0.3), str(c), "1", "1", "1"])
        down = TrendSeries(rows(400, 500, -1, H1), "1H", 50)
        out = optimize({"A-USDC": chart}, "30m", strategies=("HMA",), filters={"1H": down})
        filtered = [r for r in out["candidates"] if r["market_filter"] == "1H"]
        self.assertTrue(filtered)
        self.assertTrue(all(r["trades"] == 0 and r["settings"]["mf_enabled"] for r in filtered))


if __name__ == "__main__":
    unittest.main()
