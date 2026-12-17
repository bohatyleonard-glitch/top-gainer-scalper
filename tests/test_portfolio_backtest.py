import unittest
from decimal import Decimal

from botko_engine.portfolio_backtest import ApexPortfolioBacktest, PortfolioBacktestConfig


def candles(count=105, *, start=1_700_000_000_000, low_by_index=None):
    rows = []
    for i in range(count):
        low = (low_by_index or {}).get(i, "99")
        rows.append([str(start + i * 900_000), "100", "100.2", low, "100",
                     "10", "1000", "1000", "1"])
    return rows


class ScriptedStrategy:
    def __init__(self, reader, clock, instrument, signals):
        self.reader, self.instrument, self.signals = reader, instrument, signals
        self.active = False

    def evaluate(self, instrument, timeframe):
        ts = int(self.reader(instrument, timeframe, 300)["data"][0][0])
        return {
            "signal_candle_ts": str(ts),
            "signal_candle_confirmed": True,
            "buy": self.signals.get((instrument, ts, "BUY"), False) and not self.active,
            "sell": self.signals.get((instrument, ts, "SELL"), False) and self.active,
        }

    def mark_buy(self, instrument, candle_ts=""):
        self.active = True

    def mark_sell(self, instrument, candle_ts=""):
        self.active = False


class PortfolioBacktestTests(unittest.TestCase):
    def make_runner(self, signals, **config):
        def factory(reader, clock):
            # Reader's instrument is passed by evaluate; capture it through
            # the signal lookup rather than assuming a single pair.
            class PerPair(ScriptedStrategy):
                def __init__(self, reader, clock):
                    self.reader, self.signals, self.active = reader, signals, False
                def evaluate(self, instrument, timeframe):
                    ts = int(self.reader(instrument, timeframe, 300)["data"][0][0])
                    return {
                        "signal_candle_ts": str(ts), "signal_candle_confirmed": True,
                        "buy": signals.get((instrument, ts, "BUY"), False) and not self.active,
                        "sell": signals.get((instrument, ts, "SELL"), False) and self.active,
                    }
                def mark_buy(self, instrument, candle_ts=""):
                    self.active = True
                def mark_sell(self, instrument, candle_ts=""):
                    self.active = False
            return PerPair(reader, clock)
        defaults = dict(initial_balance_usdc=Decimal("1000"),
                        max_order_usdc=Decimal("100"), max_position_usdc=Decimal("100"),
                        max_total_exposure_usdc=Decimal("100"), max_open_positions=1,
                        risk_per_trade_pct=Decimal("1"), usdc_reserve_pct=Decimal("1"),
                        fee_per_side_pct=Decimal("0.1"), slippage_per_side_pct=Decimal("0.05"))
        defaults.update(config)
        return ApexPortfolioBacktest(config=PortfolioBacktestConfig(**defaults),
                                     strategy_factory=factory)

    def test_shared_exposure_allows_only_first_simultaneous_buy(self):
        a, b = candles(), candles()
        ts = int(a[99][0])
        result = self.make_runner({
            ("AAA-USDC", ts, "BUY"): True,
            ("BBB-USDC", ts, "BUY"): True,
        }).run({"AAA-USDC": a, "BBB-USDC": b})
        self.assertEqual(len(result.open_positions), 1)
        self.assertEqual(result.open_positions[0]["instrument"], "AAA-USDC")
        self.assertEqual(result.blocked_entries, 1)
        self.assertLessEqual(result.open_positions[0]["marked_value_usdc"], Decimal("100"))

    def test_buy_fills_only_at_next_candle_open(self):
        rows = candles()
        ts = int(rows[99][0])
        result = self.make_runner({("AAA-USDC", ts, "BUY"): True}).run({"AAA-USDC": rows})
        self.assertEqual(len(result.open_positions), 1)
        self.assertEqual(result.open_positions[0]["entry_timestamp_ms"], int(rows[100][0]))

    def test_strategy_clock_uses_fill_open_then_confirmed_close(self):
        rows = candles()
        signal_ts = int(rows[99][0])
        observed = {}

        def factory(reader, clock):
            class ClockStrategy:
                def evaluate(self, instrument, timeframe):
                    candle_ts = int(reader(instrument, timeframe, 300)["data"][0][0])
                    if "fill_clock" in observed and "post_fill_evaluation_clock" not in observed:
                        observed["post_fill_evaluation_clock"] = clock()
                    return {
                        "signal_candle_ts": str(candle_ts),
                        "signal_candle_confirmed": True,
                        "buy": candle_ts == signal_ts,
                        "sell": False,
                    }

                def mark_buy(self, instrument, candle_ts=""):
                    observed["fill_clock"] = clock()

                def mark_sell(self, instrument, candle_ts=""):
                    pass

            return ClockStrategy()

        runner = ApexPortfolioBacktest(
            config=PortfolioBacktestConfig(
                initial_balance_usdc=Decimal("1000"),
                max_order_usdc=Decimal("100"),
                max_position_usdc=Decimal("100"),
                max_total_exposure_usdc=Decimal("100"),
                max_open_positions=1,
            ),
            strategy_factory=factory,
        )
        runner.run({"AAA-USDC": rows})

        fill_open_ms = int(rows[100][0])
        self.assertEqual(observed["fill_clock"], fill_open_ms / 1000.0)
        self.assertEqual(
            observed["post_fill_evaluation_clock"],
            (fill_open_ms + 900_000) / 1000.0,
        )

    def test_rejects_timestamp_misaligned_instrument_histories(self):
        a, b = candles(), candles()
        b = candles(start=1_700_000_900_000)
        with self.assertRaisesRegex(ValueError, "timestamp-aligned"):
            self.make_runner({}).run({"AAA-USDC": a, "BBB-USDC": b})

    def test_rejects_non_usdc_pair(self):
        with self.assertRaisesRegex(ValueError, "USDC"):
            self.make_runner({}).run({"AAA-USDT": candles()})

    def test_maximum_parallel_positions_cannot_exceed_ten(self):
        with self.assertRaisesRegex(ValueError, "between 1 and 10"):
            PortfolioBacktestConfig(max_open_positions=11)


if __name__ == "__main__":
    unittest.main()
