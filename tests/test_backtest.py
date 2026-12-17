import unittest
from decimal import Decimal

from botko_engine.backtest import ApexBacktest, BacktestConfig
from botko_engine.exit_manager import ExitSettings


def candles(count=105, *, low_by_index=None):
    rows = []
    start = 1_700_000_000_000
    for i in range(count):
        low = (low_by_index or {}).get(i, "99")
        rows.append([
            str(start + i * 900_000), "100", "100.2", low, "100",
            "10", "1000", "1000", "1",
        ])
    return rows


class ScriptedStrategy:
    def __init__(self, reader, clock, signals):
        self.reader = reader
        self.clock = clock
        self.signals = signals
        self.active_positions = set()

    def evaluate(self, instrument, timeframe):
        payload = self.reader(instrument, timeframe, 300)
        ts = str(payload["data"][0][0])
        return {
            "signal_candle_ts": ts,
            "signal_candle_confirmed": True,
            "buy": self.signals.get((int(ts), "BUY"), False) and instrument.split("-")[0] not in self.active_positions,
            "sell": self.signals.get((int(ts), "SELL"), False) and instrument.split("-")[0] in self.active_positions,
        }

    def mark_buy(self, instrument, candle_ts=""):
        self.active_positions.add(instrument.split("-")[0])

    def mark_sell(self, instrument, candle_ts=""):
        self.active_positions.discard(instrument.split("-")[0])


class BacktestTests(unittest.TestCase):
    def make_backtest(self, signals, *, exit_settings=None, config=None):
        def factory(reader, clock):
            return ScriptedStrategy(reader, clock, signals)
        return ApexBacktest(
            instrument="AAA-USDC",
            exit_settings=exit_settings or ExitSettings(),
            config=config or BacktestConfig(
                initial_balance_usdc=Decimal("1000"),
                order_quote_usdc=Decimal("100"),
                fee_per_side_pct=Decimal("0.1"),
                slippage_per_side_pct=Decimal("0.05"),
            ),
            strategy_factory=factory,
        )

    def test_entry_executes_no_earlier_than_next_candle_open_and_accounts_costs(self):
        rows = candles()
        buy_ts = int(rows[99][0])
        sell_ts = int(rows[101][0])
        result = self.make_backtest({
            (buy_ts, "BUY"): True,
            (sell_ts, "SELL"): True,
        }).run(rows)

        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.instrument, "AAA-USDC")
        self.assertEqual(trade.signal_entry_candle_ts, buy_ts)
        self.assertEqual(trade.entry_timestamp_ms, int(rows[100][0]))
        self.assertEqual(trade.exit_timestamp_ms, int(rows[102][0]))
        self.assertGreater(trade.entry_price, Decimal("100"))
        self.assertLess(trade.exit_price, Decimal("100"))
        self.assertLess(trade.net_pnl_usdc, Decimal("0"))
        self.assertEqual(result.candles_tested, len(rows))

    def test_existing_stop_is_checked_conservatively_before_current_candle_high(self):
        rows = candles(low_by_index={100: "96"})
        buy_ts = int(rows[99][0])
        result = self.make_backtest({(buy_ts, "BUY"): True}).run(rows)

        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.entry_timestamp_ms, int(rows[100][0]))
        self.assertEqual(trade.exit_timestamp_ms, int(rows[100][0]))
        self.assertIn("protective stop", trade.exit_reason.lower())
        self.assertLess(trade.exit_price, Decimal("97.45"))

    def test_rejects_gapped_history_instead_of_fabricating_rsi(self):
        rows = candles()
        rows[100][0] = str(int(rows[100][0]) + 900_000)
        with self.assertRaisesRegex(ValueError, "gap"):
            self.make_backtest({}).run(rows)

    def test_rejects_unconfirmed_candles(self):
        rows = candles()
        rows[100][8] = "0"
        with self.assertRaisesRegex(ValueError, "confirmed"):
            self.make_backtest({}).run(rows)

    def test_pending_signal_on_last_candle_is_not_filled_using_same_close(self):
        rows = candles(100)
        buy_ts = int(rows[-1][0])
        result = self.make_backtest({(buy_ts, "BUY"): True}).run(rows)
        self.assertEqual(result.trades, ())
        self.assertEqual(result.pending_action, "BUY")
        self.assertEqual(result.open_position_quantity, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
