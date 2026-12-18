import types
import unittest
from decimal import Decimal

from botko_engine.strategy.volume_fib import (
    VolumeFibSettings, VolumeFibStrategy, ema, heikin_ashi, last_pivots, linreg_slope, wma,
)

TF = 900_000
T0 = 1_797_000_000_000


def row(i, o, h, l, c, v, confirm="1"):
    return [str(T0 + i * TF), str(o), str(h), str(l), str(c), str(v), "0", "0", confirm]


def reader_for(rows):
    newest_first = list(reversed(rows))
    return lambda inst, bar, limit: {"code": "0", "data": newest_first[:limit]}


def choppy_then_rally(n_flat=120, n_up=8):
    rows, price = [], 100.0
    for i in range(n_flat):
        up = i % 2 == 0
        o = price
        c = price + (0.05 if up else -0.05)
        rows.append(row(i, o, max(o, c) + 0.02, min(o, c) - 0.02, c, 10))
        price = c
    for k in range(n_up):
        i = n_flat + k
        o = price
        c = price * 1.004
        rows.append(row(i, o, c + 0.05, o - 0.01, c, 50 + 40 * k))
        price = c
    return rows


class IndicatorMathTests(unittest.TestCase):
    def test_ema_matches_tradingview_recursion(self):
        out = ema([1, 2, 3], 3)  # alpha 0.5, seeded with first value
        self.assertEqual(out, [1, 1.5, 2.25])

    def test_wma_and_linreg_slope(self):
        self.assertEqual(wma([1, 2, 3], 3)[-1], (1 * 1 + 2 * 2 + 3 * 3) / 6)
        self.assertAlmostEqual(linreg_slope([1, 3, 5, 7], 3)[-1], 2.0)
        self.assertEqual(linreg_slope([1, 3, 5], 1), [0.0, 0.0, 0.0])

    def test_heikin_ashi_and_pivots(self):
        ha = heikin_ashi([{"ts": 0, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 1}])
        self.assertEqual(ha[0]["close"], 10.5)
        self.assertEqual(ha[0]["open"], 10.5)
        highs = [1, 2, 5, 2, 1, 1]
        lows = [5, 4, 1, 4, 5, 5]
        piv = last_pivots(highs, lows, 2)
        self.assertEqual(piv[3], (None, None))      # not confirmed yet
        self.assertEqual(piv[4], (5, 1))             # confirmed 2 bars later


class VolumeFibSignalTests(unittest.TestCase):
    def test_all_green_buys_on_volume_rally_only_on_confirmed_candles(self):
        rows = choppy_then_rally()
        strat = VolumeFibStrategy(reader_for(rows))
        result = strat.evaluate("BTC-USDC", "15m")
        self.assertTrue(result["volume_bullish"])
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["signal_candle_ts"], rows[-1][0])
        # An unconfirmed (still forming) candle is ignored.
        forming = rows + [row(len(rows), 1, 1, 1, 1, 1, confirm="0")]
        self.assertEqual(VolumeFibStrategy(reader_for(forming)).evaluate("BTC-USDC")["signal_candle_ts"], rows[-1][0])

    def test_no_buy_while_volume_weak_and_holds_when_active(self):
        rows = choppy_then_rally(n_up=0)
        self.assertNotEqual(VolumeFibStrategy(reader_for(rows)).evaluate("BTC-USDC")["signal"], "BUY")
        strat = VolumeFibStrategy(reader_for(choppy_then_rally()))
        strat.mark_buy("BTC-USDC")
        self.assertEqual(strat.evaluate("BTC-USDC")["signal"], "HOLD")

    def test_not_enough_data(self):
        self.assertEqual(VolumeFibStrategy(reader_for(choppy_then_rally(10, 2))).evaluate("X-USDC")["signal"], "NO_DATA")

    def test_settings_validation(self):
        for bad in ({"mode": "X"}, {"fast_len": 30}, {"fib_level": "0.7"},
                    {"stop_loss_enabled": False, "use_trailing": False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                VolumeFibSettings(**bad).validate()


class VolumeFibExitTests(unittest.TestCase):
    def make(self, closes, entry=100.0, **settings):
        rows = [row(i, 100, 100.2, 99.8, 100, 10) for i in range(100)]
        start = len(rows)
        prev = 100.0
        for k, c in enumerate(closes):
            rows.append(row(start + k, prev, max(prev, c) + 0.01, min(prev, c) - 0.01, c, 10))
            prev = c
        defaults = {"use_ha_exit": False}
        defaults.update(settings)
        strat = VolumeFibStrategy(reader_for(rows), VolumeFibSettings(**defaults))
        position = types.SimpleNamespace(instrument="BTC-USDC", average_entry_price=Decimal(str(entry)),
                                         opened_at_ms=T0 + start * TF - 1, quantity=Decimal("1"))
        return strat.exit_decision(position, "15m")

    def test_hold_while_price_moves_little(self):
        self.assertEqual(self.make([100.1, 100.2])["reason"], "")

    def test_fixed_stop_loss(self):
        d = self.make([99.0, 97.9], stop_loss_pct=2.0, trail_pct=5.0)
        self.assertEqual(d["reason"], "STOP_LOSS")
        self.assertAlmostEqual(d["live_stop"], 98.0)

    def test_trailing_stop_from_highest_close(self):
        self.assertEqual(self.make([101.0, 102.0, 100.4], trail_pct=1.5, use_trailing_tp=False)["reason"], "TRAILING_STOP")

    def test_break_even_never_below_entry(self):
        d = self.make([100.4, 99.95], trail_pct=1.5, be_trigger_pct=0.35, use_trailing_tp=False)
        self.assertEqual(d["reason"], "BE_STOP")

    def test_trailing_take_profit(self):
        d = self.make([100.9, 101.5, 101.25], ttp_trigger_pct=0.8, ttp_callback_pct=0.2, trail_pct=5.0)
        self.assertEqual(d["reason"], "TRAILING_TP")

    def test_heikin_ashi_exit_after_red_candles(self):
        d = self.make([100.05, 99.5, 99.0], use_ha_exit=True, ha_exit_consecutive=2, trail_pct=5.0,
                      use_breakeven=False, use_trailing_tp=False)
        self.assertEqual(d["reason"], "HA_EXIT")


if __name__ == "__main__":
    unittest.main()
