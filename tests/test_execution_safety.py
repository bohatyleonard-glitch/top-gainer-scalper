"""Order recovery, dust handling and strategy gate behaviour needed for auto-trading."""
import os
import tempfile
import time
import unittest
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.core.models import ExecutionFill
from botko_engine.exchanges.okx_client import OKXError
from botko_engine.orders.service import MISSING_ORDER_GRACE_MS, OrderOutcomeUnknown, OrderService
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.strategy.apex_612 import Apex612Settings, Apex612Strategy


def make_service(test, *, settings=None):
    okx = Mock()
    okx.require_account_allowed_usdc_spot_pair.side_effect = lambda value: str(value).upper()
    okx.get_instrument_rules.return_value = {
        "state": "live", "quoteCcy": "USDC", "lotSz": "0.0001", "tickSz": "0.1",
        "minSz": "0.0001", "minNotional": "1",
    }
    okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "1000"}]}]}
    okx.get_ticker.side_effect = lambda instrument: {"data": [{"instId": instrument, "last": "50000"}]}
    okx.place_limit_ioc_order.return_value = {"code": "0", "data": [{"sCode": "0", "ordId": "ord-1"}]}
    accounting = Mock()
    accounting.sync_order.return_value = {"complete": True}
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    store = SQLiteStore(os.path.join(tmp.name, "botko.sqlite3"))
    store.save_engine_settings(settings or {
        "capital_usdc": "1000", "max_order_usdc": "100", "max_position_usdc": "1000",
        "max_exposure_usdc": "1000", "max_open_positions": "4",
    }, 1000)
    return OrderService(okx, accounting, max_quote_per_order=Decimal("100"), state_store=store), okx, store


class OrderRecoveryTests(unittest.TestCase):
    def test_okx_application_error_on_post_is_rejected_not_blocking(self):
        service, okx, store = make_service(self)
        okx.place_limit_ioc_order.side_effect = OKXError("OKX API error 1: All operations failed", code="1")
        with self.assertRaises(OKXError) as caught:
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertNotIsInstance(caught.exception, OrderOutcomeUnknown)
        self.assertIsNone(store.get_unresolved_order_intent())
        self.assertEqual(store.active_order_reservations(), [])

    def test_transport_error_on_post_stays_unknown(self):
        service, okx, store = make_service(self)
        okx.place_limit_ioc_order.side_effect = OKXError("OKX transport/HTTP error: reset")
        with self.assertRaises(OrderOutcomeUnknown):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertEqual(store.get_unresolved_order_intent()["status"], "UNKNOWN")

    def test_missing_order_is_closed_only_after_grace_period(self):
        service, okx, store = make_service(self)
        okx.get_order_by_client_id.side_effect = OKXError("OKX API error 51603: Order does not exist", code="51603")
        now_ms = int(time.time() * 1000)
        store.create_order_intent(client_order_id="BKSFRESH", instrument="BTC-USDC", side="buy",
                                  created_at_ms=now_ms - 1000)
        result = service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKSFRESH")
        self.assertFalse(result["resolved"])
        self.assertEqual(store.get_order_intent("BKSFRESH")["status"], "PENDING")

        store.create_order_intent(client_order_id="BKSOLD", instrument="BTC-USDC", side="buy",
                                  created_at_ms=now_ms - MISSING_ORDER_GRACE_MS - 1000)
        result = service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKSOLD")
        self.assertTrue(result["resolved"])
        intent = store.get_order_intent("BKSOLD")
        self.assertEqual((intent["status"], intent["error_code"]), ("REJECTED", "NOT_FOUND"))

    def test_missing_order_with_known_ord_id_is_never_closed(self):
        service, okx, store = make_service(self)
        okx.get_order_by_client_id.side_effect = OKXError("OKX API error 51603", code="51603")
        old = int(time.time() * 1000) - MISSING_ORDER_GRACE_MS - 1000
        store.create_order_intent(client_order_id="BKSACK", instrument="BTC-USDC", side="buy", created_at_ms=old)
        store.update_order_intent("BKSACK", status="UNKNOWN", order_id="ord-9", updated_at_ms=old)
        self.assertFalse(service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKSACK")["resolved"])
        self.assertEqual(store.get_order_intent("BKSACK")["status"], "UNKNOWN")

    def test_strategy_prefix_and_invalid_prefix(self):
        service, okx, _ = make_service(self)
        result = service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000",
                                          client_id_prefix="BKS")
        self.assertTrue(result["clOrdId"].startswith("BKS"))
        with self.assertRaises(ValueError):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000",
                                     client_id_prefix="XYZ")

    def test_dust_position_does_not_occupy_open_position_slot(self):
        service, okx, store = make_service(self, settings={
            "capital_usdc": "1000", "max_order_usdc": "100", "max_position_usdc": "1000",
            "max_exposure_usdc": "1000", "max_open_positions": "1",
        })
        store.insert_fill(ExecutionFill(
            "OKX", "DEMO", "ETH-USDC", "o1", "BKSDUST", "t1", "buy", Decimal("0.0001"), Decimal("3000"),
            Decimal("0"), "USDC", 1000, net_base_qty=Decimal("0.0001"),
        ))  # 0.0001 ETH at 3000 = 0.30 USDC
        okx.get_ticker.side_effect = lambda instrument: {"data": [{
            "instId": instrument, "last": "3000" if instrument == "ETH-USDC" else "50000"}]}
        service.dust_value_usdc = Decimal("0.1")
        with self.assertRaisesRegex(ValueError, "maximálny počet"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        service.dust_value_usdc = Decimal("1")
        service._last_submit_monotonic = 0.0
        result = service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertEqual(result["ordId"], "ord-1")


class StrategyGateTests(unittest.TestCase):
    def make_strategy(self, **settings):
        rows = [[str(1_700_000_000_000 + i * 900_000), "100", "101", "99", "100", "1", "1", "0", "1"]
                for i in range(40)]
        strategy = Apex612Strategy(lambda *_: {"code": "0", "data": list(reversed(rows))},
                                   Apex612Settings(rsi_15m_filter_enabled=False, reentry_cooldown_sec=0, **settings))
        strategy.rsi_values = (50.0, 50.0)

        def fake_rsi(closes):
            values = [50.0] * len(closes)
            values[-2], values[-1] = strategy.rsi_values
            return values

        strategy._rsi = fake_rsi
        return strategy

    def test_unexecuted_signal_does_not_consume_fresh_buy_gate(self):
        strategy = self.make_strategy()
        strategy.awaiting_fresh_buy["SOL"] = True
        strategy.rsi_was_below_buy["SOL"] = True
        strategy.rsi_values = (34.0, 36.0)
        self.assertTrue(strategy.evaluate("SOL-USDC", "15m")["buy"])
        self.assertTrue(strategy.awaiting_fresh_buy["SOL"])
        strategy.mark_buy("SOL-USDC", "c1")
        self.assertFalse(strategy.awaiting_fresh_buy["SOL"])

    def test_mode_a_blocks_second_entry(self):
        strategy = self.make_strategy(entry_mode="A")
        strategy.mark_buy("SOL-USDC", "c0")
        strategy.rsi_values = (39.0, 41.0)
        result = strategy.evaluate("SOL-USDC", "15m")
        self.assertEqual(result["signal"], "HOLD")
        self.assertFalse(result["buy"])

    def test_mode_b_sequence_and_limit(self):
        strategy = self.make_strategy(entry_mode="B")
        strategy.rsi_values = (51.0, 53.0)
        self.assertFalse(strategy.evaluate("SOL-USDC", "15m")["buy"])  # BUY3 first is not allowed
        strategy.rsi_values = (34.0, 36.0)
        self.assertEqual(strategy.evaluate("SOL-USDC", "15m")["buy_zone"], "BUY1 (35)")
        strategy.mark_buy("SOL-USDC", "c0")
        strategy.rsi_values = (51.0, 53.0)
        self.assertFalse(strategy.evaluate("SOL-USDC", "15m")["buy"])  # must be BUY2 next
        strategy.rsi_values = (39.0, 41.0)
        result = strategy.evaluate("SOL-USDC", "15m")
        self.assertEqual((result["signal"], result["buy_zone"]), ("BUY", "BUY2 (40)"))
        strategy.mark_buy("SOL-USDC", "c1")
        strategy.rsi_values = (51.0, 53.0)
        self.assertTrue(strategy.evaluate("SOL-USDC", "15m")["buy"])
        strategy.mark_buy("SOL-USDC", "c2")
        strategy.rsi_values = (34.0, 36.0)
        self.assertFalse(strategy.evaluate("SOL-USDC", "15m")["buy"])
        self.assertEqual(strategy.entries_filled["SOL"], 3)

    def test_sell_wins_over_mode_b_buy(self):
        strategy = self.make_strategy(entry_mode="B")
        strategy.mark_buy("SOL-USDC", "c0")
        strategy.rsi_values = (71.0, 69.0)
        result = strategy.evaluate("SOL-USDC", "15m")
        self.assertEqual(result["signal"], "SELL")
        self.assertFalse(result["buy"])

    def test_invalid_entry_mode_rejected(self):
        with self.assertRaises(ValueError):
            Apex612Settings(entry_mode="C").validate()


if __name__ == "__main__":
    unittest.main()
