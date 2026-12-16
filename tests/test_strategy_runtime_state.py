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
