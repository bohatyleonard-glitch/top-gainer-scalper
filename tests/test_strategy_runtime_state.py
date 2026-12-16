import tempfile
import time
import unittest
from pathlib import Path

from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy


class StrategyRuntimePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = SQLiteStore(str(Path(self.temp_dir.name) / "runtime.sqlite3"))

    def reader(self, symbol, timeframe, limit):
        return {"code": "0", "data": []}

    def test_mark_sell_state_survives_strategy_restart(self):
        first = Apex612Strategy(
            self.reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        first.mark_sell("SOL-USDC", "1700000000000")

        restored = Apex612Strategy(
            self.reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )

        self.assertIn("SOL", restored.awaiting_fresh_buy)
        self.assertTrue(restored.awaiting_fresh_buy["SOL"])
        self.assertEqual(restored.last_sell_candle["SOL"], "1700000000000")
        self.assertGreater(restored.last_trade_time["SOL"], 0)
        # Position state is intentionally not trusted from strategy storage.
        self.assertNotIn("SOL", restored.active_positions)

    def test_mark_buy_candle_and_cooldown_survive_strategy_restart(self):
        first = Apex612Strategy(
            self.reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        first.mark_buy("BTC-USDC", "1700000000000")

        restored = Apex612Strategy(
            self.reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )

        self.assertEqual(restored.last_buy_candle["BTC"], "1700000000000")
        self.assertGreaterEqual(restored.last_trade_time["BTC"], time.time() - 5)

    def test_rsi_zone_history_flag_survives_evaluation_restart(self):
        def candle_reader(symbol, timeframe, limit):
            chronological = [
                [str(1_700_000_000_000 + i * 900_000), "100", "101", "99",
                 "100", "10", "1000", "0", "1"]
                for i in range(40)
            ]
            return {"code": "0", "data": list(reversed(chronological))}

        first = Apex612Strategy(
            candle_reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        first._rsi = lambda closes: [40.0] * len(closes)
        first.evaluate("SOL-USDC", "15m")

        restored = Apex612Strategy(
            candle_reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        self.assertTrue(restored.rsi_was_below_buy["SOL"])

    def test_last_buy_candle_blocks_duplicate_signal_after_restart(self):
        def candle_reader(symbol, timeframe, limit):
            chronological = [
                [str(1_700_000_000_000 + i * 900_000), "100", "101", "99",
                 "100", "10", "1000", "0", "1"]
                for i in range(40)
            ]
            return {"code": "0", "data": list(reversed(chronological))}

        signal_candle = str(1_700_000_000_000 + 39 * 900_000)
        first = Apex612Strategy(
            candle_reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        first.mark_buy("SOL-USDC", signal_candle)

        restored = Apex612Strategy(
            candle_reader,
            Apex612Settings(rsi_15m_filter_enabled=False),
            runtime_store=self.store,
        )
        restored.active_positions.clear()
        restored.last_trade_time["SOL"] = 0.0
        restored._persist_runtime_state("SOL")
        restored._rsi = lambda closes: [34.0 if i == len(closes) - 2 else
                                        36.0 if i == len(closes) - 1 else 50.0
                                        for i in range(len(closes))]

        result = restored.evaluate("SOL-USDC", "15m")

        self.assertFalse(result["buy"])
        self.assertIn("Čakám na nový RSI BUY", result["block_reason"])

    def test_runtime_state_is_scoped_to_usdc_spot_instruments(self):
        with self.assertRaises(ValueError):
            self.store.save_strategy_runtime_state(
                "apex_612_rsi", "BTC-USDT",
                {"last_trade_time": 1}, int(time.time() * 1000),
            )

    def test_non_finite_runtime_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.save_strategy_runtime_state(
                "apex_612_rsi", "BTC-USDC",
                {"last_trade_time": float("nan")}, int(time.time() * 1000),
            )


if __name__ == "__main__":
    unittest.main()
