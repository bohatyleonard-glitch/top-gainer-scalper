import unittest

from botko_engine.positions import PositionManager


class EntryTimestampStore:
    def __init__(self, fills):
        self.fills = fills

    def list_strategy_fills(self, strategy_id, instrument=None):
        rows = list(self.fills)
        return [r for r in rows if instrument is None or r["instrument"] == instrument]


class StrategyEntryTimestampTests(unittest.TestCase):
    def manager(self, fills):
        return PositionManager(EntryTimestampStore(fills))

    def fill(self, side, ts, qty):
        return {
            "instrument": "BTC-USDC", "side": side,
            "quantity": str(qty), "net_base_qty": str(qty),
            "timestamp_ms": ts,
        }

    def test_returns_first_buy_timestamp_of_current_open_position(self):
        manager = self.manager([
            self.fill("buy", 1000, "1"),
            self.fill("sell", 2000, "0.4"),
        ])
        self.assertEqual(
            manager.get_strategy_position_entry_timestamp_ms("apex_612_rsi", "BTC-USDC"),
            1000,
        )

    def test_reentry_after_flat_uses_new_opening_buy_timestamp(self):
        manager = self.manager([
            self.fill("buy", 1000, "1"),
            self.fill("sell", 2000, "1"),
            self.fill("buy", 3000, "0.5"),
        ])
        self.assertEqual(
            manager.get_strategy_position_entry_timestamp_ms("apex_612_rsi", "BTC-USDC"),
            3000,
        )

    def test_flat_position_has_no_opening_timestamp(self):
        manager = self.manager([
            self.fill("buy", 1000, "1"),
            self.fill("sell", 2000, "1"),
        ])
        self.assertIsNone(
            manager.get_strategy_position_entry_timestamp_ms("apex_612_rsi", "BTC-USDC")
        )

    def test_sell_cannot_exceed_strategy_inventory(self):
        manager = self.manager([self.fill("sell", 2000, "1")])
        with self.assertRaisesRegex(RuntimeError, "exceed"):
            manager.get_strategy_position_entry_timestamp_ms("apex_612_rsi", "BTC-USDC")


if __name__ == "__main__":
    unittest.main()
