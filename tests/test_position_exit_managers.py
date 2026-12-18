import os
import tempfile
import unittest
from decimal import Decimal

from botko_engine.core.models import ExecutionFill
from botko_engine.positions.manager import PositionManager
from botko_engine.positions.exit_manager import ExitManager
from botko_engine.storage.sqlite_store import SQLiteStore


class PositionManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(os.path.join(self.tmp.name, "botko.sqlite3"))
        self.manager = PositionManager(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def add_fill(self, side, qty, price, net, fee="0", fee_ccy="USDC", ts=1000, trade="t1"):
        self.store.insert_fill(ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="o-" + trade, client_order_id="BKO_" + trade, trade_id=trade,
            side=side, quantity=Decimal(qty), price=Decimal(price), fee=Decimal(fee),
            fee_currency=fee_ccy, timestamp_ms=ts, base_currency="BTC",
            quote_currency="USDC", net_base_qty=Decimal(net),
        ))

    def test_builds_position_from_net_base_and_quote_fee_adjusted_cost(self):
        self.add_fill("buy", "1", "100", "0.999", "-0.1", ts=1000)
        position = self.manager.list_open_positions()[0]
        self.assertEqual(position.quantity, Decimal("0.999"))
        self.assertEqual(position.remaining_cost_usdc, Decimal("100.1"))
        self.assertEqual(position.average_entry_price, Decimal("100.1") / Decimal("0.999"))

    def test_partial_sell_reduces_quantity_and_weighted_cost(self):
        self.add_fill("buy", "1", "100", "1", ts=1000, trade="buy")
        self.add_fill("sell", "0.4", "110", "0.4", ts=2000, trade="sell")
        position = self.manager.get_open_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.6"))
        self.assertEqual(position.remaining_cost_usdc, Decimal("60"))

    def test_same_timestamp_numeric_trade_ids_are_sorted_numerically(self):
        # OKX trade IDs are numeric strings: lexical ordering would put "10"
        # before "2" and replay this SELL before its BUY.
        self.add_fill("buy", "0.1", "100", "0.1", ts=1000, trade="2")
        self.add_fill("sell", "0.1", "110", "0.1", ts=1000, trade="10")
        self.assertEqual(self.manager.list_open_positions(), [])

    def test_new_buy_after_dust_remainder_starts_a_new_holding(self):
        self.add_fill("buy", "584.59", "0.034", "584.59", ts=1000, trade="1")
        self.add_fill("sell", "584.5", "0.033", "584.5", ts=2000, trade="2")  # 0.09 dust left
        self.assertEqual(self.manager.get_open_position("BTC-USDC").opened_at_ms, 1000)
        self.add_fill("buy", "584.6", "0.034", "584.6", ts=3000, trade="3")
        position = self.manager.get_open_position("BTC-USDC")
        self.assertEqual(position.opened_at_ms, 3000)
        self.assertEqual(position.quantity, Decimal("584.69"))

    def test_partial_exit_keeps_opening_time(self):
        self.add_fill("buy", "1", "100", "1", ts=1000, trade="1")
        self.add_fill("sell", "0.5", "101", "0.5", ts=2000, trade="2")
        self.add_fill("buy", "1", "100", "1", ts=3000, trade="3")
        self.assertEqual(self.manager.get_open_position("BTC-USDC").opened_at_ms, 1000)

    def test_foreign_fills_are_excluded(self):
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="manual", client_order_id="MANUAL", trade_id="foreign",
            side="buy", quantity=Decimal("1"), price=Decimal("100"), fee=Decimal("0"),
            fee_currency="USDC", timestamp_ms=1000, base_currency="BTC",
            quote_currency="USDC", net_base_qty=Decimal("1"),
        )
        self.store.insert_fill(fill)
        self.assertEqual(self.manager.list_open_positions(), [])

    def test_over_sell_is_a_hard_accounting_error(self):
        self.add_fill("buy", "0.1", "100", "0.1", ts=1000, trade="buy")
        self.add_fill("sell", "0.2", "110", "0.2", ts=2000, trade="sell")
        with self.assertRaisesRegex(ValueError, "prevyšuje"):
            self.manager.list_open_positions()


class ExitManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(os.path.join(self.tmp.name, "botko.sqlite3"))
        self.store.insert_fill(ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="buy", client_order_id="BKO_BUY", trade_id="buy-fill",
            side="buy", quantity=Decimal("1"), price=Decimal("100"), fee=Decimal("0"),
            fee_currency="USDC", timestamp_ms=1000, base_currency="BTC",
            quote_currency="USDC", net_base_qty=Decimal("1"),
        ))
        self.position = PositionManager(self.store).get_open_position("BTC-USDC")
        self.manager = ExitManager(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def candle(self, ts, high, low, close=None, confirm="1"):
        return {"timestamp_ms": ts, "high": str(high), "low": str(low),
                "close": str(close if close is not None else high), "confirm": confirm}

    def test_initial_stop_loss_is_2_55_percent(self):
        result = self.manager.evaluate(self.position, self.candle(2000, "100", "97", "98"))
        self.assertEqual(result.action, "EXIT_SIGNAL")
        self.assertEqual(result.reason, "STOP_LOSS")
        self.assertEqual(result.stop_price, Decimal("97.4500"))
        self.assertFalse(result.order_submitted)

    def test_break_even_reserve_activates_after_half_percent_gain(self):
        first = self.manager.evaluate(self.position, self.candle(2000, "100.6", "100.5", "100.55"))
        self.assertEqual(first.action, "HOLD")
        self.assertEqual(first.stop_price, Decimal("97.4500"))
        # The confirmed first-candle high activates BE only for the next candle.
        result = self.manager.evaluate(self.position, self.candle(3000, "100.6", "100.5", "100.55"))
        self.assertEqual(result.action, "HOLD")
        self.assertEqual(result.reason, "NO_EXIT")
        self.assertEqual(result.stop_price, Decimal("100.4500"))

    def test_trailing_stop_uses_only_peaks_from_prior_confirmed_candles(self):
        first = self.manager.evaluate(self.position, self.candle(2000, "101", "100.8", "100.9"))
        # The first candle's high cannot activate a stop before its low is evaluated.
        self.assertEqual(first.stop_price, Decimal("97.4500"))
        self.assertEqual(first.action, "HOLD")
        second = self.manager.evaluate(self.position, self.candle(3000, "101.5", "101.0", "101.2"))
        # The prior candle's high activates TTP for this candle.
        self.assertEqual(second.stop_price, Decimal("100.6465"))
        third = self.manager.evaluate(self.position, self.candle(4000, "101.5", "100.9", "101.0"))
        self.assertEqual(third.stop_price, Decimal("101.14475"))
        self.assertEqual(third.action, "EXIT_SIGNAL")
        self.assertEqual(third.reason, "TRAILING_TTP")

    def test_same_candle_high_cannot_create_a_false_trailing_exit(self):
        result = self.manager.evaluate(self.position, self.candle(2000, "110", "99", "105"))
        self.assertEqual(result.action, "HOLD")
        self.assertEqual(result.reason, "NO_EXIT")
        repeated = self.manager.evaluate(self.position, self.candle(2000, "110", "99", "105"))
        self.assertEqual(result.as_dict(), repeated.as_dict())

    def test_additional_buy_resets_peak_when_weighted_entry_changes(self):
        self.manager.evaluate(self.position, self.candle(2000, "101", "100.8", "100.9"))
        self.store.insert_fill(ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="buy-2", client_order_id="BKO_BUY_2", trade_id="buy-fill-2",
            side="buy", quantity=Decimal("1"), price=Decimal("90"), fee=Decimal("0"),
            fee_currency="USDC", timestamp_ms=2500, base_currency="BTC",
            quote_currency="USDC", net_base_qty=Decimal("1"),
        ))
        averaged_position = PositionManager(self.store).get_open_position("BTC-USDC")
        self.assertEqual(averaged_position.average_entry_price, Decimal("95"))
        # The old 101 peak belongs to the previous cost basis. It must not
        # activate a trailing stop for the newly averaged 95 entry.
        result = self.manager.evaluate(averaged_position, self.candle(3000, "95.4", "95.2", "95.3"))
        self.assertEqual(result.action, "HOLD")
        self.assertEqual(result.reason, "NO_EXIT")
        self.assertEqual(result.stop_price, Decimal("92.5775"))

    def test_legacy_state_without_cached_decision_fails_closed_for_same_candle(self):
        self.store.save_strategy_state("BOTKO_EXIT_MANAGER_V1", "BTC-USDC", {
            "opened_at_ms": self.position.opened_at_ms,
            "peak_price": "110",
            "last_candle_timestamp_ms": 2000,
        }, 2000)
        with self.assertRaisesRegex(ValueError, "ďalšiu potvrdenú sviečku|nemá uložené rozhodnutie"):
            self.manager.evaluate(self.position, self.candle(2000, "110", "99", "105"))

    def test_unconfirmed_candle_rejected_and_duplicate_is_idempotent(self):
        with self.assertRaisesRegex(ValueError, "potvrdené"):
            self.manager.evaluate(self.position, self.candle(2000, "100", "99", "99.5", "0"))
        first = self.manager.evaluate(self.position, self.candle(2000, "100", "99", "99.5"))
        repeated = self.manager.evaluate(self.position, self.candle(2000, "100", "99", "99.5"))
        self.assertEqual(first.as_dict(), repeated.as_dict())
        with self.assertRaisesRegex(ValueError, "staršiu"):
            self.manager.evaluate(self.position, self.candle(1500, "100", "99", "99.5"))


if __name__ == "__main__":
    unittest.main()
