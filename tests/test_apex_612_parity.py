"""Regression/parity checks against the pure RSI routines in supplied APEX 6.12.

The legacy APEX file is a full application with global state and network access,
so these tests reproduce only its deterministic math/crossover rules as a small
reference oracle. They do not import or execute the legacy trading application.
"""
import unittest

from botko_engine.strategy.apex_612 import (
    Apex612Settings,
    Apex612Strategy,
    compute_heikin_ashi_closes,
    compute_tradingview_rsi_series,
    smooth_rsi_series,
)


def legacy_apex_rsi(closes, length):
    n = len(closes)
    values = [None] * n
    if n <= length or length < 2:
        return values
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        elif diff < 0:
            losses[i] = -diff
    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    if avg_loss == 0.0:
        values[length] = 100.0 if avg_gain > 0 else 50.0
    else:
        values[length] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(length + 1, n):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        if avg_loss == 0.0:
            values[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            values[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return values


def legacy_apex_smooth(values, mode="EMA", length=3):
    n = len(values)
    length = max(1, min(30, int(length)))
    if length <= 1 or n == 0:
        return list(values)
    mode = str(mode or "EMA").upper().strip()
    out = [None] * n
    first = next((i for i, v in enumerate(values) if v is not None), None)
    if first is None:
        return out
    if mode == "SMA":
        for i in range(first + length - 1, n):
            window = [values[j] for j in range(i - length + 1, i + 1) if values[j] is not None]
            if len(window) == length:
                out[i] = sum(window) / length
        return out
    alpha = 1.0 / length if mode == "RMA" else 2.0 / (length + 1.0)
    valid = [(i, float(values[i])) for i in range(first, n) if values[i] is not None]
    if len(valid) < length:
        return out
    init_idx, _ = valid[length - 1]
    acc = sum(v for _, v in valid[:length]) / length
    out[init_idx] = acc
    for idx, value in valid[length:]:
        acc = alpha * value + (1.0 - alpha) * acc
        out[idx] = acc
    return out


def legacy_apex_ha(candles):
    result = []
    prev_open = prev_close = None
    for candle in candles:
        o, high, low, close = (float(candle[i]) for i in (1, 2, 3, 4))
        ha_close = (o + high + low + close) / 4.0
        ha_open = (o + close) / 2.0 if prev_open is None else (prev_open + prev_close) / 2.0
        result.append(ha_close)
        prev_open, prev_close = ha_open, ha_close
    return result


def legacy_crosses(values, levels, sell_level):
    """Return BUY levels crossed up and whether SELL crossed down, per APEX."""
    previous, current = values[-2], values[-1]
    buys = [level for level in levels if previous <= level and current > level]
    sell = previous >= sell_level and current < sell_level
    return buys, sell


class Apex612MathParityTests(unittest.TestCase):
    def setUp(self):
        self.close_fixtures = [
            [100.0 + i * 0.7 for i in range(80)],
            [180.0 - i * 0.9 for i in range(80)],
            [100.0 + ((i * 17) % 23) - ((i * 7) % 11) for i in range(100)],
            [100.0 + 8.0 * __import__("math").sin(i / 3.7) + i * 0.03 for i in range(120)],
        ]

    def assert_series_equal(self, actual, expected):
        self.assertEqual(len(actual), len(expected))
        for a, e in zip(actual, expected):
            if e is None:
                self.assertIsNone(a)
            else:
                self.assertIsNotNone(a)
                self.assertAlmostEqual(a, e, places=12)

    def test_wilder_rsi_matches_original_apex_on_fixed_close_fixtures(self):
        for closes in self.close_fixtures:
            with self.subTest(length=len(closes)):
                self.assert_series_equal(
                    compute_tradingview_rsi_series(closes, 14),
                    legacy_apex_rsi(closes, 14),
                )

    def test_sma_ema_and_rma_smoothing_match_original_apex(self):
        for closes in self.close_fixtures:
            raw = legacy_apex_rsi(closes, 14)
            for mode in ("SMA", "EMA", "RMA"):
                with self.subTest(mode=mode, length=len(closes)):
                    self.assert_series_equal(
                        smooth_rsi_series(raw, mode, 3),
                        legacy_apex_smooth(raw, mode, 3),
                    )

    def test_heikin_ashi_closes_match_original_apex(self):
        candles = []
        for i in range(90):
            close = 100.0 + ((i * 13) % 19) - ((i * 5) % 7)
            open_price = close - ((i % 5) - 2) * 0.4
            candles.append([str(i), open_price, max(open_price, close) + 1.1,
                            min(open_price, close) - 0.9, close])
        actual = compute_heikin_ashi_closes(candles)
        expected = legacy_apex_ha(candles)
        for a, e in zip(actual, expected):
            self.assertAlmostEqual(a, e, places=12)

    def test_buy1_buy2_buy3_and_sell_signals_match_legacy_cross_rules(self):
        fixtures = {
            "BUY1": [100.0,99.0,100.0,98.0,97.5,95.5,96.0,96.5,97.0,99.0,99.5,98.5,96.5,97.0,95.0,95.5,96.0,97.0,95.0,97.0,97.5,97.0,99.0,98.0,99.0,97.0,96.5,94.5,92.5,90.5,92.5,93.5,91.5,92.0,94.0,93.0,93.5,95.5,92.5,97.5],
            "BUY2": [100.0,100.5,101.0,99.0,98.5,99.5,100.0,100.5,100.0,100.5,100.0,101.0,100.0,101.0,100.0,99.5,98.5,96.5,97.5,97.0,98.0,100.0,101.0,100.0,99.5,97.5,99.5,97.5,99.5,99.0,99.5,100.5,98.5,98.0,98.5,98.0,99.0,101.0,99.0,104.0],
            "BUY3": [100.0,99.0,99.5,101.5,102.0,104.0,103.5,104.0,103.0,103.5,104.5,103.5,104.5,105.5,104.5,102.5,100.5,100.0,101.0,101.5,99.5,98.5,97.5,96.5,98.5,96.5,97.0,99.0,99.5,100.5,101.0,99.0,98.5,99.5,100.0,102.0,100.0,102.0,101.0,106.0],
            "SELL": [100.0,99.0,98.5,96.5,98.5,99.0,99.5,98.5,96.5,94.5,92.5,93.0,94.0,93.5,91.5,90.5,91.5,92.5,92.0,91.5,90.5,88.5,88.0,87.0,85.0,87.0,86.5,86.0,85.0,84.0,83.5,83.0,85.0,87.0,86.5,84.5,85.5,85.0,88.0,83.0],
        }
        for name, closes in fixtures.items():
            with self.subTest(signal=name):
                # The final row is deliberately open. Both legacy APEX and
                # Botko therefore evaluate the same 40 closed candles.
                candles = []
                for i, close in enumerate(closes):
                    candles.append([str(1700000000000 + i * 900000), str(close),
                                    str(close + 0.4), str(close - 0.4), str(close),
                                    "10", "10", "1000", "1"])
                last = closes[-1]
                candles.append([str(1700000000000 + len(closes) * 900000), str(last),
                                str(last + 0.4), str(last - 0.4), str(last),
                                "10", "10", "1000", "0"])
                raw = legacy_apex_rsi(closes, 2)
                legacy_buys, legacy_sell = legacy_crosses(raw, [35.0, 40.0, 52.0], 70.0)
                settings = Apex612Settings(
                    rsi_len=2, rsi_smooth_enabled=False, rsi_only_confirmed=True,
                    rsi_15m_filter_enabled=False, reentry_cooldown_sec=0,
                    require_fresh_buy_after_exit=False,
                    rsi_buy1_enabled=(name == "BUY1"),
                    rsi_buy2_enabled=(name == "BUY2"),
                    rsi_buy3_enabled=(name == "BUY3"),
                )
                strategy = Apex612Strategy(
                    lambda *_: {"code": "0", "data": list(reversed(candles))}, settings
                )
                if name == "SELL":
                    strategy.mark_buy("BTC-USDC")
                result = strategy.evaluate("BTC-USDC", "15m")
                if name.startswith("BUY"):
                    expected_zone = name
                    self.assertTrue(legacy_buys)
                    self.assertEqual(result["buy_zone"].split()[0], expected_zone)
                    self.assertTrue(result["buy"])
                else:
                    self.assertTrue(legacy_sell)
                    self.assertTrue(result["sell"])


class ConfirmedCandlePolicyTests(unittest.TestCase):
    @staticmethod
    def make_candles(count=40, last_confirm="1"):
        rows = []
        for i in range(count):
            close = 100.0 + i * 0.1
            confirm = last_confirm if i == count - 1 else "1"
            rows.append([str(1700000000000 + i * 900000), str(close),
                         str(close + 0.5), str(close - 0.5), str(close),
                         "10", "10", "1000", confirm])
        return rows

    def test_botko_uses_newest_candle_when_okx_marks_it_confirmed(self):
        chronological = self.make_candles()
        # OKX returns newest first; strategy reverses before evaluating.
        response = {"code": "0", "data": list(reversed(chronological))}
        settings = Apex612Settings(rsi_len=2, rsi_smooth_enabled=False,
                                   rsi_only_confirmed=True, rsi_15m_filter_enabled=False)
        strategy = Apex612Strategy(lambda *_: response, settings)
        result = strategy.evaluate("BTC-USDC", "15m")
        self.assertEqual(result["signal_candle_ts"], chronological[-1][0])
        # Legacy APEX's only_conf branch unconditionally sliced candles[:-1],
        # so the same all-confirmed fixture would have selected the prior row.
        self.assertEqual(str(chronological[-2][0]), str(int(chronological[-1][0]) - 900000))

    def test_botko_excludes_last_candle_when_okx_marks_it_open(self):
        chronological = self.make_candles(last_confirm="0")
        response = {"code": "0", "data": list(reversed(chronological))}
        settings = Apex612Settings(rsi_len=2, rsi_smooth_enabled=False,
                                   rsi_only_confirmed=True, rsi_15m_filter_enabled=False)
        strategy = Apex612Strategy(lambda *_: response, settings)
        result = strategy.evaluate("BTC-USDC", "15m")
        self.assertEqual(result["signal_candle_ts"], chronological[-2][0])


if __name__ == "__main__":
    unittest.main()
