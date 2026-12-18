import unittest
from decimal import Decimal
from types import SimpleNamespace

from botko_engine.backtest.engine import replay
from botko_engine.strategy.indicators import ema
from botko_engine.strategy.trend import TrendPullbackSettings, TrendPullbackStrategy

TF = 1_800_000
H4 = 14_400_000


def rows(candles):
    """OKX rows newest first, confirmed."""
    return [[str(c["ts"]), str(c["open"]), str(c["high"]), str(c["low"]), str(c["close"]), "1", "1", "1", "1"]
            for c in reversed(candles)]


def trend_series(n, start, step, ms, t0=0):
    out = []
    for i in range(n):
        close = start + step * i
        out.append({"ts": t0 + i * ms, "open": close - step / 2, "high": close + abs(step), "low": close - abs(step),
                    "close": close})
    return out


def pullback_chart():
    base = trend_series(296, 100, 0.1, TF)
    fast = ema([c["close"] for c in base], 50)[-1]
    t = base[-1]["ts"]
    dips = []
    for k, close in enumerate((fast + 0.6, fast + 0.3, fast + 0.2), 1):
        dips.append({"ts": t + k * TF, "open": close + 0.2, "high": close + 0.3, "low": fast * 0.999, "close": close})
    last = {"ts": t + 4 * TF, "open": dips[-1]["close"], "high": dips[-1]["high"] + 0.8,
            "low": dips[-1]["close"] - 0.05, "close": dips[-1]["high"] + 0.5}
    return base + dips + [last]


class TrendPullbackTests(unittest.TestCase):
    def make(self, chart, pair_up=True, btc_up=True):
        h4_pair = trend_series(300, 50 if pair_up else 150, 0.3 if pair_up else -0.3, H4)
        h4_btc = trend_series(300, 50 if btc_up else 150, 0.3 if btc_up else -0.3, H4)

        def reader(inst, bar, limit):
            if bar == "4H":
                return {"code": "0", "data": rows(h4_btc if inst == "BTC-USDC" else h4_pair)}
            return {"code": "0", "data": rows(chart)}
        return TrendPullbackStrategy(reader)

    def test_buys_pullback_in_uptrend(self):
        ev = self.make(pullback_chart()).evaluate("SUI-USDC", "30m")
        self.assertTrue(ev["buy"], ev)
        self.assertEqual(ev["signal"], "BUY")
        self.assertTrue(ev["tp_pair_up"] and ev["tp_btc_up"])

    def test_blocks_when_btc_falls(self):
        ev = self.make(pullback_chart(), btc_up=False).evaluate("SUI-USDC", "30m")
        self.assertFalse(ev["buy"])
        self.assertIn("BTC", ev["block_reason"])

    def test_blocks_when_pair_trend_down(self):
        ev = self.make(pullback_chart(), pair_up=False).evaluate("SUI-USDC", "30m")
        self.assertFalse(ev["buy"])
        self.assertIn("pod EMA", ev["block_reason"])

    def test_stop_is_clamped_and_trails(self):
        chart = pullback_chart()
        strat = self.make(chart)
        entry = chart[-1]["close"]
        pos = SimpleNamespace(instrument="SUI-USDC", average_entry_price=Decimal(str(entry)),
                              opened_at_ms=chart[-1]["ts"] + TF)
        d = strat.exit_decision(pos, "30m")
        pct = (entry - d["live_stop"]) / entry * 100
        self.assertGreaterEqual(pct, 1.5 - 1e-9)
        self.assertLessEqual(pct, 4.0 + 1e-9)
        # price runs up strongly after the fill -> the ATR trailing stop rises above the initial stop
        t = chart[-1]["ts"]
        run = [{"ts": t + k * TF, "open": entry + k, "high": entry + k + 0.5, "low": entry + k - 0.3,
                "close": entry + k + 0.3} for k in range(1, 15)]
        strat2 = self.make(chart + run)
        d2 = strat2.exit_decision(pos, "30m")
        self.assertGreater(d2["live_stop"], d["live_stop"])
        self.assertEqual(d2["reason"], "")

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            TrendPullbackSettings(min_sl_pct=5, max_sl_pct=2).validate()
        with self.assertRaises(ValueError):
            TrendPullbackSettings(htf="15m").validate()

    def test_backtest_feed_has_no_look_ahead(self):
        chart = trend_series(400, 100, 0.05, TF, t0=H4 * 10)
        feed = trend_series(200, 50, 0.3, H4)
        seen = []

        class Probe:
            settings = TrendPullbackSettings()

            def evaluate(self, symbol, tf):
                data = self.candle_reader("BTC-USDC", "4H", 300)["data"]
                cur_close = self.candle_reader(symbol, tf, 1)["data"][0]
                seen.append((int(data[0][0]) + H4, int(cur_close[0]) + TF) if data else None)
                return {"buy": False}

            def mark_sell(self, *a):
                pass

        raw = [[str(c["ts"]), str(c["open"]), str(c["high"]), str(c["low"]), str(c["close"]), "1", "1", "1"]
               for c in chart]
        feed_rows = [[str(c["ts"]), str(c["open"]), str(c["high"]), str(c["low"]), str(c["close"]), "1", "1", "1"]
                     for c in feed]
        replay("SUI-USDC", raw, Probe(), "30m", feeds={("BTC-USDC", "4h"): feed_rows})
        checked = [s for s in seen if s]
        self.assertTrue(checked)
        self.assertTrue(all(feed_close <= cur_close for feed_close, cur_close in checked))


if __name__ == "__main__":
    unittest.main()
