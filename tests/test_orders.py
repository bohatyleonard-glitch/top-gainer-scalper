import unittest
from decimal import Decimal
from unittest.mock import Mock
from types import SimpleNamespace

from botko_engine.orders.service import OrderService, OrderOutcomeUnknown


class MemoryIntentStore:
    def __init__(self):
        self.intents = {}

    def has_unresolved_order_intents(self):
        return any(x["status"] in {
            "PREPARED", "UNKNOWN", "ACKNOWLEDGED_PENDING_ACCOUNTING"
        } for x in self.intents.values())

    def list_unresolved_order_intents(self):
        return [dict(x) for x in self.intents.values() if x["status"] in {
            "PREPARED", "UNKNOWN", "ACKNOWLEDGED_PENDING_ACCOUNTING"
        }]

    def create_order_intent(self, intent):
        self.intents[intent["client_order_id"]] = {
            **intent, "account_mode": "DEMO", "exchange": "OKX",
            "status": "PREPARED", "order_id": "", "error": ""
        }

    def update_order_intent(self, client_order_id, **kwargs):
        self.intents[client_order_id].update(kwargs)

    def get_order_intent(self, client_order_id):
        return self.intents.get(client_order_id)


class MemoryPositionManager:
    def __init__(self, quantity=Decimal("0.02")):
        self.quantity = quantity

    def get_position(self, instrument):
        return SimpleNamespace(
            instrument=instrument, quantity=self.quantity, is_open=self.quantity > 0
        )


class OrderServiceTests(unittest.TestCase):
    def make_service(self):
        okx = Mock()
        okx.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        okx.get_instrument_rules.return_value = {
            "state": "live", "quoteCcy": "USDC", "lotSz": "0.0001",
            "tickSz": "0.1", "minSz": "0.0001", "minNotional": "1",
        }
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "1000"}]}]}
        okx.place_limit_ioc_order.return_value = {"code": "0", "data": [{"sCode": "0", "ordId": "ord-1"}]}
        accounting = Mock()
        accounting.sync_order.return_value = {"complete": True, "status": "filled", "fills_inserted": 1}
        accounting.store = MemoryIntentStore()
        return OrderService(
            okx, accounting, position_manager=MemoryPositionManager(),
            max_quote_per_order=Decimal("100")
        ), okx, accounting

    def test_buy_order_is_normalized_and_reconciled(self):
        service, okx, accounting = self.make_service()
        result = service.submit_limit_ioc(instrument="btc-usdc", side="BUY", size="0.00109", price="50000.09")
        self.assertEqual(result["mode"], "DEMO")
        self.assertEqual(result["size"], "0.0010")
        self.assertEqual(result["limit_price"], "50000.0")
        self.assertEqual(result["ordId"], "ord-1")
        okx.place_limit_ioc_order.assert_called_once()
        accounting.sync_order.assert_called_once_with("BTC-USDC", "ord-1")

    def test_order_above_safety_cap_is_rejected(self):
        service, okx, _ = self.make_service()
        with self.assertRaisesRegex(ValueError, "prekračuje DEMO limit"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.01", price="20000")
        okx.place_limit_ioc_order.assert_not_called()

    def test_insufficient_quote_balance_is_rejected(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "10"}]}]}
        with self.assertRaisesRegex(ValueError, "Nedostatočný dostupný zostatok"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.01", price="5000")
        okx.place_limit_ioc_order.assert_not_called()

    def test_sell_above_buy_cap_is_allowed_to_reduce_position(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "1"}]}]
        }
        result = service.submit_limit_ioc(
            instrument="BTC-USDC", side="sell", size="0.01", price="20000"
        )
        self.assertEqual(result["side"], "SELL")
        okx.place_limit_ioc_order.assert_called_once()

    def test_sell_checks_base_balance(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "BTC", "availBal": "0.02"}]}]}
        result = service.submit_limit_ioc(instrument="BTC-USDC", side="sell", size="0.001", price="50000")
        self.assertEqual(result["side"], "SELL")
        okx.get_balance.assert_called_once_with("BTC")


    def test_sell_cannot_exceed_reconciled_botko_inventory(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "1"}]}]
        }
        with self.assertRaisesRegex(ValueError, "exceeds fee-reserved Botko inventory"):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="sell", size="0.03", price="1000"
            )
        okx.place_limit_ioc_order.assert_not_called()


    def test_strategy_sell_is_limited_to_strategy_owned_inventory(self):
        service, okx, _ = self.make_service()

        class StrategyAwarePositions(MemoryPositionManager):
            def get_strategy_position(self, strategy_id, instrument):
                self.strategy_lookup = (strategy_id, instrument)
                return SimpleNamespace(
                    instrument=instrument, quantity=Decimal("0.001"),
                    is_open=True,
                )

        positions = StrategyAwarePositions(Decimal("0.02"))
        service.positions = positions
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "1"}]}]
        }
        with self.assertRaisesRegex(ValueError, "fee-reserved strategy inventory"):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="sell", size="0.002", price="1000",
                strategy_id="apex_612_rsi", signal_candle_ts="1700000000000",
                signal_id="apex_612_rsi:BTC-USDC:1700000000000:SELL",
            )
        self.assertEqual(positions.strategy_lookup, ("apex_612_rsi", "BTC-USDC"))
        okx.place_limit_ioc_order.assert_not_called()

    def test_sell_reserves_base_fee_buffer_from_full_position(self):
        service, okx, _ = self.make_service()
        service.positions = MemoryPositionManager(Decimal("0.02"))
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "1"}]}]
        }
        with self.assertRaisesRegex(ValueError, "fee-reserved Botko inventory"):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="sell", size="0.02", price="1000"
            )
        okx.place_limit_ioc_order.assert_not_called()

    def test_sell_requires_base_fee_buffer_in_exchange_balance(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "0.001005"}]}]
        }
        with self.assertRaisesRegex(ValueError, "Nedostatočný dostupný zostatok"):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="sell", size="0.001", price="1000"
            )
        okx.place_limit_ioc_order.assert_not_called()

    def test_sell_fails_closed_without_position_manager(self):
        service, okx, accounting = self.make_service()
        service.positions = None
        okx.get_balance.return_value = {
            "data": [{"details": [{"ccy": "BTC", "availBal": "1"}]}]
        }
        with self.assertRaisesRegex(RuntimeError, "PositionManager is required"):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="sell", size="0.001", price="50000"
            )
        okx.place_limit_ioc_order.assert_not_called()

    def test_uncertain_post_is_never_retried_and_returns_client_id_for_reconcile(self):
        service, okx, _ = self.make_service()
        okx.place_limit_ioc_order.side_effect = TimeoutError("simulated timeout")
        with self.assertRaises(OrderOutcomeUnknown) as caught:
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertTrue(caught.exception.client_order_id.startswith("BKO"))
        okx.place_limit_ioc_order.assert_called_once()

    def test_reconcile_by_client_id_only_reads_and_syncs_existing_order(self):
        service, okx, accounting = self.make_service()
        okx.get_order_by_client_id.return_value = {"code": "0", "data": [{"ordId": "ord-2", "clOrdId": "BKO123456789", "instId": "BTC-USDC"}]}
        accounting.store.create_order_intent({
            "client_order_id": "BKO123456789", "instrument": "BTC-USDC", "side": "buy",
            "requested_size": "0.001", "limit_price": "50000", "created_at_ms": 1,
        })
        result = service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKO123456789")
        self.assertTrue(result["resolved"])
        self.assertEqual(result["ordId"], "ord-2")
        okx.place_limit_ioc_order.assert_not_called()
        accounting.sync_order.assert_called_once_with("BTC-USDC", "ord-2")



    def test_reconcile_requires_persisted_intent(self):
        service, okx, _ = self.make_service()
        with self.assertRaisesRegex(ValueError, "Neznámy clOrdId"):
            service.reconcile_by_client_id(
                instrument="BTC-USDC", client_order_id="BKO123456789"
            )
        okx.get_order_by_client_id.assert_not_called()

    def test_reconcile_rejects_mismatched_exchange_client_id(self):
        service, okx, accounting = self.make_service()
        accounting.store.create_order_intent({
            "client_order_id": "BKO123456789", "instrument": "BTC-USDC", "side": "buy",
            "requested_size": "0.001", "limit_price": "50000", "created_at_ms": 1,
        })
        okx.get_order_by_client_id.return_value = {
            "code": "0", "data": [{
                "ordId": "ord-2", "clOrdId": "BKOOTHER123", "instId": "BTC-USDC"
            }]
        }
        with self.assertRaisesRegex(Exception, "clOrdId does not match"):
            service.reconcile_by_client_id(
                instrument="BTC-USDC", client_order_id="BKO123456789"
            )
        accounting.sync_order.assert_not_called()
        okx.place_limit_ioc_order.assert_not_called()

    def test_reconcile_rejects_mismatched_exchange_instrument(self):
        service, okx, accounting = self.make_service()
        accounting.store.create_order_intent({
            "client_order_id": "BKO123456789", "instrument": "BTC-USDC", "side": "buy",
            "requested_size": "0.001", "limit_price": "50000", "created_at_ms": 1,
        })
        okx.get_order_by_client_id.return_value = {
            "code": "0", "data": [{
                "ordId": "ord-2", "clOrdId": "BKO123456789", "instId": "ETH-USDC"
            }]
        }
        with self.assertRaisesRegex(Exception, "instrument does not match"):
            service.reconcile_by_client_id(
                instrument="BTC-USDC", client_order_id="BKO123456789"
            )
        accounting.sync_order.assert_not_called()

    def test_intent_is_persisted_before_exchange_post(self):
        service, okx, accounting = self.make_service()
        result = service.submit_limit_ioc(
            instrument="BTC-USDC", side="buy", size="0.001", price="50000"
        )
        intent = accounting.store.get_order_intent(result["clOrdId"])
        self.assertEqual(intent["status"], "RECONCILED")
        self.assertEqual(intent["order_id"], "ord-1")
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)

    def test_unknown_post_is_persisted_and_blocks_new_submission(self):
        service, okx, accounting = self.make_service()
        okx.place_limit_ioc_order.side_effect = TimeoutError("simulated timeout")
        with self.assertRaises(OrderOutcomeUnknown) as caught:
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.001", price="50000"
            )
        intent = accounting.store.get_order_intent(caught.exception.client_order_id)
        self.assertEqual(intent["status"], "UNKNOWN")
        okx.place_limit_ioc_order.side_effect = None
        with self.assertRaises(OrderOutcomeUnknown):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.001", price="50000"
            )
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)

    def test_pending_intent_reconciliation_never_posts_again(self):
        service, okx, accounting = self.make_service()
        accounting.store.create_order_intent({
            "client_order_id": "BKO123456789", "instrument": "BTC-USDC", "side": "buy",
            "requested_size": "0.001", "limit_price": "50000", "created_at_ms": 1,
        })
        okx.get_order_by_client_id.return_value = {"code": "0", "data": []}
        result = service.reconcile_pending_intents()
        self.assertFalse(result[0]["resolved"])
        okx.place_limit_ioc_order.assert_not_called()


    def test_fill_complete_but_nonterminal_order_remains_locked(self):
        service, okx, accounting = self.make_service()
        accounting.sync_order.return_value = {
            "complete": True, "status": "live", "fills_inserted": 1,
        }
        result = service.submit_limit_ioc(
            instrument="BTC-USDC", side="buy", size="0.001", price="50000"
        )
        self.assertEqual(result["intent_status"], "ACKNOWLEDGED_PENDING_ACCOUNTING")
        self.assertTrue(accounting.store.has_unresolved_order_intents())
        with self.assertRaises(OrderOutcomeUnknown):
            service.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.001", price="50000"
            )
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)

    def test_persisted_intent_exists_before_post_is_called(self):
        service, okx, accounting = self.make_service()
        def verify_intent(*args, **kwargs):
            client_id = args[-1]
            self.assertEqual(
                accounting.store.get_order_intent(client_id)["status"], "PREPARED"
            )
            return {"code": "0", "data": [{"sCode": "0", "ordId": "ord-1"}]}
        okx.place_limit_ioc_order.side_effect = verify_intent
        service.submit_limit_ioc(
            instrument="BTC-USDC", side="buy", size="0.001", price="50000"
        )

    def test_manual_orders_have_short_global_submission_pause(self):
        service, okx, _ = self.make_service()
        service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        with self.assertRaisesRegex(ValueError, "aspoň 2 sekundy"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)


if __name__ == "__main__":
    unittest.main()
