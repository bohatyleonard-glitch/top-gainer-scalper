import unittest
import os
import tempfile
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.orders.service import OrderService, OrderOutcomeUnknown
from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.core.models import ExecutionFill


class OrderServiceTests(unittest.TestCase):
    def make_service(self):
        okx = Mock()
        okx.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        okx.get_instrument_rules.return_value = {
            "state": "live", "quoteCcy": "USDC", "lotSz": "0.0001",
            "tickSz": "0.1", "minSz": "0.0001", "minNotional": "1",
        }
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "USDC", "availBal": "1000"}]}]}
        okx.get_ticker.side_effect = lambda instrument: {
            "data": [{"instId": instrument, "last": "50000"}]
        }
        okx.place_limit_ioc_order.return_value = {"code": "0", "data": [{"sCode": "0", "ordId": "ord-1"}]}
        accounting = Mock()
        accounting.sync_order.return_value = {"complete": True, "fills_inserted": 1}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SQLiteStore(os.path.join(tmp.name, "botko.sqlite3"))
        store.save_engine_settings({
            "capital_usdc": "1000", "max_order_usdc": "100",
            "max_position_usdc": "1000", "max_exposure_usdc": "1000",
            "max_open_positions": "4",
        }, 1000)
        return OrderService(okx, accounting, max_quote_per_order=Decimal("100"), state_store=store), okx, accounting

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

    def test_sell_checks_base_balance(self):
        service, okx, _ = self.make_service()
        okx.get_balance.return_value = {"data": [{"details": [{"ccy": "BTC", "availBal": "0.02"}]}]}
        result = service.submit_limit_ioc(instrument="BTC-USDC", side="sell", size="0.001", price="50000")
        self.assertEqual(result["side"], "SELL")
        okx.get_balance.assert_called_once_with("BTC")

    def test_uncertain_post_is_never_retried_and_returns_client_id_for_reconcile(self):
        service, okx, _ = self.make_service()
        okx.place_limit_ioc_order.side_effect = TimeoutError("simulated timeout")
        with self.assertRaises(OrderOutcomeUnknown) as caught:
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertTrue(caught.exception.client_order_id.startswith("BKO"))
        okx.place_limit_ioc_order.assert_called_once()

    def test_reconcile_by_client_id_only_reads_and_syncs_existing_order(self):
        service, okx, accounting = self.make_service()
        okx.get_order_by_client_id.return_value = {"code": "0", "data": [{"ordId": "ord-2"}]}
        result = service.reconcile_by_client_id(instrument="BTC-USDC", client_order_id="BKO123456789")
        self.assertTrue(result["resolved"])
        self.assertEqual(result["ordId"], "ord-2")
        okx.place_limit_ioc_order.assert_not_called()
        accounting.sync_order.assert_called_once_with("BTC-USDC", "ord-2")

    def test_manual_orders_have_short_global_submission_pause(self):
        service, okx, _ = self.make_service()
        service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        with self.assertRaisesRegex(ValueError, "aspoň 2 sekundy"):
            service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.001", price="50000")
        self.assertEqual(okx.place_limit_ioc_order.call_count, 1)


    def test_order_service_uses_saved_dashboard_order_limit_above_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "5000", "max_order_usdc": "1200",
                "max_position_usdc": "2000", "max_exposure_usdc": "4500",
                "max_open_positions": "4",
            }, 1000)
            service, okx, _ = self.make_service()
            service = OrderService(okx, service.accounting, max_quote_per_order=Decimal("100"), state_store=store)
            result = service.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.012", price="50000"
            )
            self.assertEqual(Decimal(result["estimated_quote"]), Decimal("600"))
            okx.place_limit_ioc_order.assert_called_once()

    def _add_botko_btc_position(self, store, quantity="0.01"):
        fill = ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="old-buy", client_order_id="BKO_OLD", trade_id="old-fill",
            side="buy", quantity=Decimal(quantity), price=Decimal("50000"),
            fee=Decimal("0"), fee_currency="USDC", timestamp_ms=1000,
            base_currency="BTC", quote_currency="USDC", net_base_qty=Decimal(quantity),
        )
        store.insert_fill(fill)

    def test_buy_respects_max_single_position_using_live_mark_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "2000", "max_order_usdc": "500",
                "max_position_usdc": "500", "max_exposure_usdc": "1500",
                "max_open_positions": "4",
            }, 1000)
            self._add_botko_btc_position(store)
            service, okx, _ = self.make_service()
            service = OrderService(okx, service.accounting, max_quote_per_order=Decimal("1000"), state_store=store)
            okx.get_ticker.return_value = {"data": [{"instId": "BTC-USDC", "last": "50000"}]}
            with self.assertRaisesRegex(ValueError, "limit jednej pozície"):
                service.submit_limit_ioc(instrument="BTC-USDC", side="buy", size="0.002", price="50000")
            okx.place_limit_ioc_order.assert_not_called()

    def test_buy_respects_maximum_open_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "2000", "max_order_usdc": "1000",
                "max_position_usdc": "1000", "max_exposure_usdc": "1500",
                "max_open_positions": "1",
            }, 1000)
            self._add_botko_btc_position(store, quantity="0.001")
            service, okx, _ = self.make_service()
            okx.require_account_allowed_usdc_spot_pair.return_value = "ETH-USDC"
            service = OrderService(okx, service.accounting, max_quote_per_order=Decimal("1000"), state_store=store)
            okx.get_ticker.return_value = {"data": [{"instId": "BTC-USDC", "last": "50000"}]}
            with self.assertRaisesRegex(ValueError, "maximálny počet otvorených pozícií"):
                service.submit_limit_ioc(instrument="ETH-USDC", side="buy", size="0.001", price="1000")
            okx.place_limit_ioc_order.assert_not_called()

    def test_buy_fails_closed_when_persistent_risk_settings_are_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            service, okx, _ = self.make_service()
            service = OrderService(okx, service.accounting, max_quote_per_order=Decimal("100"), state_store=store)
            with self.assertRaisesRegex(ValueError, "limity nie sú kompletne uložené"):
                service.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.001", price="50000"
                )
            okx.place_limit_ioc_order.assert_not_called()

    def test_buy_fails_closed_when_saved_order_limit_exceeds_position_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "2000", "max_order_usdc": "1500",
                "max_position_usdc": "1000", "max_exposure_usdc": "1500",
                "max_open_positions": "4",
            }, 1000)
            service, okx, accounting = self.make_service()
            service = OrderService(okx, accounting, max_quote_per_order=Decimal("1500"), state_store=store)
            with self.assertRaisesRegex(ValueError, "bezpečnostné vzťahy"):
                service.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.001", price="50000"
                )
            okx.place_limit_ioc_order.assert_not_called()

    def test_incomplete_accounting_keeps_new_orders_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "1000", "max_order_usdc": "1000",
                "max_position_usdc": "1000", "max_exposure_usdc": "1000",
                "max_open_positions": "4",
            }, 1000)
            service, okx, accounting = self.make_service()
            accounting.sync_order.return_value = {"complete": False, "fills_seen": 0}
            service = OrderService(okx, accounting, max_quote_per_order=Decimal("100"), state_store=store)
            result = service.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.001", price="50000"
            )
            self.assertFalse(result["accounting"]["complete"])
            self.assertEqual(store.get_unresolved_order_intent()["status"], "UNKNOWN")
            with self.assertRaisesRegex(ValueError, "nevyjasnený DEMO príkaz"):
                service.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.001", price="50000"
                )
            self.assertEqual(okx.place_limit_ioc_order.call_count, 1)

    def test_unknown_post_is_persisted_and_blocks_new_orders_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "1000", "max_order_usdc": "1000",
                "max_position_usdc": "1000", "max_exposure_usdc": "1000",
                "max_open_positions": "4",
            }, 1000)
            service, okx, accounting = self.make_service()
            service = OrderService(okx, accounting, max_quote_per_order=Decimal("100"), state_store=store)
            okx.place_limit_ioc_order.side_effect = TimeoutError("simulated network timeout")

            with self.assertRaises(OrderOutcomeUnknown) as caught:
                service.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.001", price="50000"
                )
            client_id = caught.exception.client_order_id
            pending = store.get_unresolved_order_intent()
            self.assertEqual(pending["client_order_id"], client_id)
            self.assertEqual(pending["status"], "UNKNOWN")

            # A fresh service instance represents a Render process restart.
            restarted = OrderService(okx, accounting, max_quote_per_order=Decimal("100"), state_store=store)
            okx.place_limit_ioc_order.side_effect = None
            with self.assertRaisesRegex(ValueError, "nevyjasnený DEMO príkaz"):
                restarted.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.001", price="50000"
                )
            self.assertEqual(okx.place_limit_ioc_order.call_count, 1)

            okx.get_order_by_client_id.return_value = {"code": "0", "data": [{
                "instId": "BTC-USDC", "clOrdId": client_id, "ordId": "ord-recovered",
            }]}
            result = restarted.reconcile_by_client_id(
                instrument="BTC-USDC", client_order_id=client_id
            )
            self.assertTrue(result["resolved"])
            self.assertEqual(result["ordId"], "ord-recovered")
            self.assertIsNone(store.get_unresolved_order_intent())

            # A new order is permitted only after the previous clOrdId is reconciled.
            next_result = restarted.submit_limit_ioc(
                instrument="BTC-USDC", side="buy", size="0.001", price="50000"
            )
            self.assertEqual(next_result["ordId"], "ord-1")
            self.assertEqual(okx.place_limit_ioc_order.call_count, 2)

    def test_reconcile_pending_order_recovers_persisted_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.create_order_intent(
                client_order_id="BKO_RECOVER_1", instrument="BTC-USDC",
                side="buy", created_at_ms=1000,
            )
            service, okx, accounting = self.make_service()
            service = OrderService(
                okx, accounting, max_quote_per_order=Decimal("100"), state_store=store
            )
            okx.get_order_by_client_id.return_value = {"code": "0", "data": [{
                "instId": "BTC-USDC", "clOrdId": "BKO_RECOVER_1", "ordId": "ord-recovered",
            }]}
            result = service.reconcile_pending_order()
            self.assertTrue(result["resolved"])
            self.assertEqual(result["ordId"], "ord-recovered")
            okx.get_order_by_client_id.assert_called_once_with("BTC-USDC", "BKO_RECOVER_1")
            okx.place_limit_ioc_order.assert_not_called()
            self.assertIsNone(store.get_unresolved_order_intent())

    def test_reconcile_pending_order_is_noop_without_unresolved_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            service, okx, _ = self.make_service()
            service = OrderService(
                okx, service.accounting, max_quote_per_order=Decimal("100"), state_store=store
            )
            self.assertIsNone(service.reconcile_pending_order())
            okx.get_order_by_client_id.assert_not_called()
            okx.place_limit_ioc_order.assert_not_called()

    def test_order_intent_rejects_invalid_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            store.create_order_intent(
                client_order_id="BKO_TEST_1", instrument="BTC-USDC",
                side="buy", created_at_ms=1000,
            )
            with self.assertRaisesRegex(ValueError, "Invalid order intent status"):
                store.update_order_intent(
                    "BKO_TEST_1", status="LIVE", updated_at_ms=2000
                )


class OrderReservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "reservations.sqlite3")
        self.store = SQLiteStore(self.path)
        self.store.save_engine_settings({
            "capital_usdc": "100", "max_order_usdc": "100",
            "max_position_usdc": "100", "max_exposure_usdc": "100",
            "max_open_positions": "2",
        }, 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def reserve(self, client_id, pair="BTC-USDC", amount="60"):
        self.store.create_buy_order_intent_with_reservation(
            client_order_id=client_id, instrument=pair, quote_amount=amount,
            market_prices={pair: "1"}, created_at_ms=1000,
        )

    def test_active_reservation_prevents_exposure_overcommit(self):
        self.reserve("BKO_FIRST")
        with self.assertRaisesRegex(ValueError, "celkovú expozíciu"):
            self.reserve("BKO_SECOND", pair="ETH-USDC")
        self.assertEqual(len(self.store.active_order_reservations()), 1)

    def test_reservation_survives_store_restart_and_releases_on_resolution(self):
        self.reserve("BKO_RESTART")
        restarted = SQLiteStore(self.path)
        self.assertEqual(len(restarted.active_order_reservations()), 1)
        restarted.update_order_intent(
            "BKO_RESTART", status="RESOLVED", order_id="ord-1", updated_at_ms=2000
        )
        self.assertEqual(restarted.active_order_reservations(), [])

    def test_transaction_rechecks_latest_botko_fill_ledger(self):
        self.store.insert_fill(ExecutionFill(
            exchange="OKX", account_mode="DEMO", instrument="BTC-USDC",
            order_id="filled", client_order_id="BKO_FILLED", trade_id="fill-1",
            side="buy", quantity=Decimal("0.5"), price=Decimal("100"),
            fee=Decimal("0"), fee_currency="USDC", timestamp_ms=1500,
            base_currency="BTC", quote_currency="USDC", net_base_qty=Decimal("0.5"),
        ))
        with self.assertRaisesRegex(ValueError, "limit jednej pozície"):
            self.store.create_buy_order_intent_with_reservation(
                client_order_id="BKO_AFTER_FILL", instrument="BTC-USDC",
                quote_amount="60", market_prices={"BTC-USDC": "100"},
                created_at_ms=2000,
            )

    def test_pending_reservation_counts_toward_maximum_open_positions(self):
        self.store.save_engine_settings({
            "capital_usdc": "100", "max_order_usdc": "100",
            "max_position_usdc": "100", "max_exposure_usdc": "100",
            "max_open_positions": "1",
        }, 2000)
        self.reserve("BKO_FIRST_PAIR", pair="BTC-USDC", amount="10")
        with self.assertRaisesRegex(ValueError, "maximálny počet pozícií"):
            self.reserve("BKO_SECOND_PAIR", pair="ETH-USDC", amount="10")

    def test_rejected_order_releases_reservation(self):
        self.reserve("BKO_REJECTED")
        self.store.update_order_intent(
            "BKO_REJECTED", status="REJECTED", error_code="51000", updated_at_ms=2000
        )
        self.assertEqual(self.store.active_order_reservations(), [])

    def test_unknown_order_keeps_capacity_reserved(self):
        self.reserve("BKO_UNKNOWN")
        self.store.update_order_intent(
            "BKO_UNKNOWN", status="UNKNOWN", updated_at_ms=2000
        )
        self.assertEqual(len(self.store.active_order_reservations()), 1)

    def test_runtime_storage_diagnostics_reports_integrity_reservations_and_limits(self):
        self.reserve("BKO_DIAGNOSTIC", pair="BTC-USDC", amount="25.50")
        self.store.update_order_intent(
            "BKO_DIAGNOSTIC", status="UNKNOWN", updated_at_ms=2000
        )
        restarted = SQLiteStore(self.path)
        result = restarted.runtime_storage_diagnostics()
        self.assertTrue(result["database"]["exists"])
        self.assertGreater(result["database"]["size_bytes"], 0)
        self.assertEqual(result["database"]["integrity_check"], "ok")
        self.assertEqual(result["active_reservations"]["count"], 1)
        self.assertEqual(result["active_reservations"]["total_quote_usdc"], "25.50")
        self.assertEqual(result["unresolved_order_intents"]["unknown"], 1)
        self.assertEqual(result["risk_settings"]["capital_usdc"], "100")

    def test_concurrent_reservations_are_serialized_by_sqlite(self):
        import threading
        barrier = threading.Barrier(2)
        outcomes = []

        def attempt(client_id):
            store = SQLiteStore(self.path)
            barrier.wait()
            try:
                store.create_buy_order_intent_with_reservation(
                    client_order_id=client_id, instrument="BTC-USDC",
                    quote_amount="60", market_prices={"BTC-USDC": "1"},
                    created_at_ms=1000,
                )
                outcomes.append("reserved")
            except ValueError:
                outcomes.append("blocked")

        threads = [
            threading.Thread(target=attempt, args=("BKO_THREAD_A",)),
            threading.Thread(target=attempt, args=("BKO_THREAD_B",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(outcomes), ["blocked", "reserved"])
        self.assertEqual(len(self.store.active_order_reservations()), 1)


if __name__ == "__main__":
    unittest.main()
