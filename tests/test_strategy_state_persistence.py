import os
import tempfile
import unittest
from decimal import Decimal

from botko_engine.core.models import ExecutionFill
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy


class StrategyStatePersistenceTests(unittest.TestCase):
    def make_reader(self, *_args):
        return {"code": "0", "data": []}

    def test_strategy_gate_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            first = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)
            first.last_trade_time["SOL"] = 123456.0
            first.last_buy_candle["SOL"] = "candle-buy"
            first.awaiting_fresh_buy["SOL"] = True
            first.rsi_was_below_buy["SOL"] = False
            first._persist_coin_state("SOL")

            restarted = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)
            self.assertEqual(restarted.last_trade_time["SOL"], 123456.0)
            self.assertEqual(restarted.last_buy_candle["SOL"], "candle-buy")
            self.assertTrue(restarted.awaiting_fresh_buy["SOL"])
            self.assertFalse(restarted.rsi_was_below_buy["SOL"])
            self.assertNotIn("SOL", restarted.active_positions)

    def test_open_positions_rebuilt_only_from_strategy_owned_fills(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            manual = ExecutionFill(
                "OKX", "DEMO", "SOL-USDC", "manual-1", "BKO123", "manual-trade",
                "buy", Decimal("2"), Decimal("100"), Decimal("0"), "USDC", 1000,
                net_base_qty=Decimal("2"),
            )
            strategy_buy = ExecutionFill(
                "OKX", "DEMO", "BTC-USDC", "strategy-1", "BKS123", "strategy-buy",
                "buy", Decimal("0.1"), Decimal("50000"), Decimal("0"), "USDC", 2000,
                net_base_qty=Decimal("0.1"),
            )
            strategy_sell_partial = ExecutionFill(
                "OKX", "DEMO", "BTC-USDC", "strategy-2", "BKS456", "strategy-sell",
                "sell", Decimal("0.04"), Decimal("51000"), Decimal("0"), "USDC", 3000,
                net_base_qty=Decimal("0.04"),
            )
            for fill in (manual, strategy_buy, strategy_sell_partial):
                self.assertTrue(store.insert_fill(fill))

            strategy = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)
            self.assertEqual(strategy.active_positions, {"BTC"})

            strategy_sell_rest = ExecutionFill(
                "OKX", "DEMO", "BTC-USDC", "strategy-3", "BKS789", "strategy-sell-2",
                "sell", Decimal("0.06"), Decimal("52000"), Decimal("0"), "USDC", 4000,
                net_base_qty=Decimal("0.06"),
            )
            self.assertTrue(store.insert_fill(strategy_sell_rest))
            strategy.refresh_active_positions()
            self.assertNotIn("BTC", strategy.active_positions)
            self.assertNotIn("SOL", strategy.active_positions)

    def test_strategy_state_table_is_created_for_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "existing.sqlite3")
            store = SQLiteStore(path)
            store.save_strategy_state("APEX_612_RSI_3ZONES", "ETH", {"awaiting_fresh_buy": True})
            self.assertTrue(store.load_strategy_states("APEX_612_RSI_3ZONES")["ETH"]["awaiting_fresh_buy"])

    def test_confirmed_buy_transition_survives_restart_and_requires_strategy_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            fill = ExecutionFill(
                "OKX", "DEMO", "SOL-USDC", "buy-1", "BKSBUY1", "trade-buy-1",
                "buy", Decimal("2"), Decimal("100"), Decimal("-0.002"), "SOL", 1000,
                net_base_qty=Decimal("1.998"),
            )
            self.assertTrue(store.insert_fill(fill))

            first = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)
            first.mark_buy("SOL-USDC", "candle-1000")
            restarted = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)

            self.assertIn("SOL", restarted.active_positions)
            self.assertEqual(restarted.last_buy_candle["SOL"], "candle-1000")
            self.assertGreater(restarted.last_trade_time["SOL"], 0)

    def test_confirmed_sell_transition_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            buy = ExecutionFill(
                "OKX", "DEMO", "ETH-USDC", "buy-1", "BKSBUY1", "trade-buy-1",
                "buy", Decimal("1"), Decimal("2000"), Decimal("0"), "USDC", 1000,
                net_base_qty=Decimal("1"),
            )
            sell = ExecutionFill(
                "OKX", "DEMO", "ETH-USDC", "sell-1", "BKSELL1", "trade-sell-1",
                "sell", Decimal("1"), Decimal("2100"), Decimal("0"), "USDC", 2000,
                net_base_qty=Decimal("1"),
            )
            self.assertTrue(store.insert_fill(buy))
            self.assertTrue(store.insert_fill(sell))

            first = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)
            first.mark_sell("ETH-USDC", "candle-2000")
            restarted = Apex612Strategy(self.make_reader, Apex612Settings(), state_store=store)

            self.assertNotIn("ETH", restarted.active_positions)
            self.assertTrue(restarted.awaiting_fresh_buy["ETH"])
            self.assertEqual(restarted.last_sell_candle["ETH"], "candle-2000")
            self.assertGreater(restarted.last_trade_time["ETH"], 0)


    def test_strategy_state_isolated_by_strategy_and_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_strategy_state("APEX_612_RSI_3ZONES", "sol", {"awaiting_fresh_buy": True}, 1000)
            store.save_strategy_state("OTHER_STRATEGY", "SOL", {"awaiting_fresh_buy": False}, 2000)
            store.save_strategy_state("APEX_612_RSI_3ZONES", "eth", {"awaiting_fresh_buy": False}, 3000)

            states = store.load_strategy_states("APEX_612_RSI_3ZONES")
            self.assertEqual(set(states), {"SOL", "ETH"})
            self.assertTrue(states["SOL"]["awaiting_fresh_buy"])
            self.assertFalse(states["ETH"]["awaiting_fresh_buy"])


if __name__ == "__main__":
    unittest.main()
