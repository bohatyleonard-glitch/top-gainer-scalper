import unittest
import tempfile
from decimal import Decimal

from botko_engine.core.models import ExecutionFill
from botko_engine.storage.sqlite_store import SQLiteStore

from botko_engine.positions import PositionManager, PositionReconciliationError


class FakeStore:
    def __init__(self, fills):
        self.fills = fills

    def list_fills(self):
        return list(self.fills)


def fill(side, quantity, price, *, fee="0", fee_currency="USDC", net_base_qty=None,
         rebate="0", rebate_currency=""):
    return {
        "instrument": "BTC-USDC", "side": side, "quantity": str(quantity),
        "price": str(price), "fee": str(fee), "fee_currency": fee_currency,
        "net_base_qty": str(net_base_qty if net_base_qty is not None else quantity),
        "rebate": str(rebate), "rebate_currency": rebate_currency,
    }


class PositionManagerTests(unittest.TestCase):
    def test_builds_open_position_from_confirmed_buy_fill(self):
        manager = PositionManager(FakeStore([fill("buy", "0.01", "50000", fee="-5")]))
        position = manager.get_position("BTC-USDC", mark_price="51000")
        self.assertEqual(position.quantity, Decimal("0.01"))
        self.assertEqual(position.cost_basis_usdc, Decimal("505"))
        self.assertEqual(position.average_entry_price, Decimal("50500"))
        self.assertEqual(position.unrealized_pnl_usdc, Decimal("5"))

    def test_base_currency_buy_fee_reduces_inventory(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000", fee="-0.00001", fee_currency="BTC",
                 net_base_qty="0.00999")
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.00999"))
        self.assertEqual(position.cost_basis_usdc, Decimal("500"))

    def test_sell_calculates_realized_pnl_and_remaining_inventory(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.208", net_base_qty="0.004"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.006"))
        self.assertEqual(position.cost_basis_usdc, Decimal("300.000"))
        self.assertEqual(position.realized_pnl_usdc, Decimal("7.792"))

    def test_sell_quote_fee_leaves_base_inventory_equal_to_gross_sold_quantity(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.208", fee_currency="USDC",
                 net_base_qty="0.004"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.006"))
        self.assertEqual(position.realized_pnl_usdc, Decimal("7.792"))

    def test_sell_base_fee_counts_as_extra_base_consumed(self):
        manager = PositionManager(FakeStore([
            fill("buy", "0.01", "50000"),
            fill("sell", "0.004", "52000", fee="-0.00001", fee_currency="BTC",
                 net_base_qty="0.00401"),
        ]))
        position = manager.get_position("BTC-USDC")
        self.assertEqual(position.quantity, Decimal("0.00599"))

    def test_rejects_sell_that_cannot_be_explained_by_fill_ledger(self):
        manager = PositionManager(FakeStore([fill("sell", "0.001", "50000")]))
        with self.assertRaisesRegex(PositionReconciliationError, "opening inventory"):
            manager.get_position("BTC-USDC")

    def test_strategy_positions_are_separated_by_order_intent_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(directory + "/botko.sqlite3")

            def add_intent(client_id, side, source, strategy_id=""):
                intent = {
                    "client_order_id": client_id,
                    "instrument": "BTC-USDC",
                    "side": side,
                    "requested_size": "0.02",
                    "limit_price": "100",
                    "created_at_ms": 1000,
                }
                if source == "STRATEGY":
                    intent.update({
                        "source": source,
                        "strategy_id": strategy_id,
                        "signal_candle_ts": str(1000 + len(client_id)),
                        "signal_id": f"{strategy_id}:BTC-USDC:{client_id}",
                    })
                store.create_order_intent(intent)
                store.update_order_intent(
                    client_id, status="ACKNOWLEDGED_PENDING_ACCOUNTING",
                    order_id="ord-" + client_id, updated_at_ms=1001,
                )
                store.update_order_intent(
                    client_id, status="RECONCILED",
                    order_id="ord-" + client_id, updated_at_ms=1002,
                )

            def add_fill(client_id, trade_id, side, quantity, timestamp):
                item = ExecutionFill(
                    exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
                    order_id="ord-" + client_id, client_order_id=client_id,
                    trade_id=trade_id, side=side, quantity=Decimal(quantity),
                    price=Decimal("100"), fee=Decimal("0"), fee_currency="USDC",
                    timestamp_ms=timestamp, base_currency="BTC", quote_currency="USDC",
                    net_base_qty=Decimal(quantity),
                )
                self.assertTrue(store.insert_fill(item))

            add_intent("APEX-BUY-1", "buy", "STRATEGY", "apex_612_rsi")
            add_fill("APEX-BUY-1", "trade-apex-buy", "buy", "0.01", 1001)
            add_intent("FIB-BUY-1", "buy", "STRATEGY", "fibonacci")
            add_fill("FIB-BUY-1", "trade-fib-buy", "buy", "0.02", 1002)
            add_intent("MANUAL-BUY", "buy", "MANUAL")
            add_fill("MANUAL-BUY", "trade-manual-buy", "buy", "0.003", 1003)
            add_intent("APEX-SELL-1", "sell", "STRATEGY", "apex_612_rsi")
            add_fill("APEX-SELL-1", "trade-apex-sell", "sell", "0.01", 1004)

            manager = PositionManager(store)
            self.assertEqual(manager.get_position("BTC-USDC").quantity, Decimal("0.023"))
            apex = manager.get_strategy_position("apex_612_rsi", "BTC-USDC")
            fibonacci = manager.get_strategy_position("fibonacci", "BTC-USDC")
            self.assertEqual(apex.quantity, Decimal("0"))
            self.assertFalse(apex.is_open)
            self.assertEqual(fibonacci.quantity, Decimal("0.02"))
            self.assertEqual(fibonacci.strategy_id, "fibonacci")

    def test_rejects_non_usdc_pair(self):
        manager = PositionManager(FakeStore([]))
        with self.assertRaisesRegex(ValueError, "USDC"):
            manager.get_position("BTC-USDT")


if __name__ == "__main__":
    unittest.main()
