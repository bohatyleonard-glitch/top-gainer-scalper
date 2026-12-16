import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import Mock

from botko_engine.accounting import AccountingService, normalize_okx_fill
from botko_engine.exchanges.okx_client import OKXError
from botko_engine.storage.sqlite_store import SQLiteStore


class AccountingTests(unittest.TestCase):
    def test_buy_base_fee_reduces_net_received_quantity(self):
        fill = normalize_okx_fill({
            "instId": "BTC-USDC", "ordId": "o1", "clOrdId": "APEXB1",
            "tradeId": "t1", "side": "buy", "fillSz": "0.01", "fillPx": "60000",
            "fee": "-0.00001", "feeCcy": "BTC", "fillTime": "1760000000000",
        }, instrument="BTC-USDC", order_id="o1", side="buy")
        self.assertEqual(fill.net_base_qty, Decimal("0.00999"))

    def test_sell_base_fee_increases_base_asset_consumed(self):
        fill = normalize_okx_fill({
            "instId": "BTC-USDC", "ordId": "o1", "tradeId": "t1", "side": "sell",
            "fillSz": "0.01", "fillPx": "60000", "fee": "-0.00001",
            "feeCcy": "BTC", "fillTime": "1760000000000",
        }, instrument="BTC-USDC", order_id="o1", side="sell")
        self.assertEqual(fill.net_base_qty, Decimal("0.01001"))

    def test_quote_fee_does_not_change_base_quantity(self):
        fill = normalize_okx_fill({
            "instId": "BTC-USDC", "ordId": "o1", "tradeId": "t1", "side": "buy",
            "fillSz": "0.01", "fillPx": "60000", "fee": "-0.6",
            "feeCcy": "USDC", "fillTime": "1760000000000",
        }, instrument="BTC-USDC", order_id="o1", side="buy")
        self.assertEqual(fill.net_base_qty, Decimal("0.01"))


    def test_sell_quote_fee_does_not_increase_base_inventory_consumed(self):
        fill = normalize_okx_fill({
            "instId": "BTC-USDC", "ordId": "o1", "tradeId": "t2", "side": "sell",
            "fillSz": "0.01", "fillPx": "60000", "fee": "-0.6",
            "feeCcy": "USDC", "fillTime": "1760000000000",
        }, instrument="BTC-USDC", order_id="o1", side="sell")
        self.assertEqual(fill.net_base_qty, Decimal("0.01"))

    def test_sell_base_rebate_reduces_net_base_consumed(self):
        fill = normalize_okx_fill({
            "instId": "BTC-USDC", "ordId": "o1", "tradeId": "t1", "side": "sell",
            "fillSz": "0.01", "fillPx": "60000", "fee": "0", "feeCcy": "USDC",
            "rebate": "0.00002", "rebateCcy": "BTC", "fillTime": "1760000000000",
        }, instrument="BTC-USDC", order_id="o1", side="sell")
        self.assertEqual(fill.net_base_qty, Decimal("0.00998"))
        self.assertEqual(fill.rebate_currency, "BTC")

    def test_fill_rejects_missing_trade_id_or_fee_currency(self):
        row = {"instId": "BTC-USDC", "ordId": "o1", "side": "buy", "fillSz": "1",
               "fillPx": "2", "fee": "0", "feeCcy": "USDC", "fillTime": "1760000000000"}
        with self.assertRaisesRegex(OKXError, "tradeId"):
            normalize_okx_fill(row, instrument="BTC-USDC", order_id="o1", side="buy")
        row["tradeId"] = "t1"
        row["feeCcy"] = ""
        with self.assertRaisesRegex(OKXError, "feeCcy"):
            normalize_okx_fill(row, instrument="BTC-USDC", order_id="o1", side="buy")

    def test_order_sync_reconciles_and_persists_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            client = Mock()
            client.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
            client.get_order.return_value = {"code": "0", "data": [{
                "instId": "BTC-USDC", "ordId": "o1", "clOrdId": "APEXB1", "side": "buy",
                "state": "filled", "accFillSz": "0.01", "avgPx": "60000", "fee": "-0.00001",
                "feeCcy": "BTC", "cTime": "1760000000000", "uTime": "1760000001000",
            }]}
            client.get_fills_for_order.return_value = [{
                "instId": "BTC-USDC", "ordId": "o1", "clOrdId": "APEXB1", "tradeId": "t1",
                "side": "buy", "fillSz": "0.01", "fillPx": "60000", "fee": "-0.00001",
                "feeCcy": "BTC", "fillTime": "1760000001000",
            }]
            old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
            os.environ["BOTKO_TAX_ARCHIVE_DIR"] = os.path.join(tmp, "tax_archives")
            try:
                service = AccountingService(client, store)
                result1 = service.sync_order("BTC-USDC", "o1")
                result2 = service.sync_order("BTC-USDC", "o1")
                csv_text = service.export_tax_csv("2025-10")
                self.assertIn("Outgoing Asset", csv_text)
                self.assertIn("BTC", csv_text)
                self.assertEqual(len(service.list_tax_archives()), 1)
            finally:
                if old_archive_dir is None:
                    os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                else:
                    os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir
            self.assertTrue(result1["complete"])
            self.assertEqual(result1["fills_inserted"], 1)
            self.assertEqual(result2["fills_inserted"], 0)
            fills = store.get_fills_for_order("BTC-USDC", "o1")
            self.assertEqual(len(fills), 1)
            self.assertEqual(fills[0]["net_base_qty"], "0.00999")
            self.assertEqual(fills[0]["trade_id"], "t1")

    def test_strategy_sell_partial_then_flat_after_restart_sets_fresh_buy_gate(self):
        from botko_engine.positions import PositionManager

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "botko.sqlite3")
            archive_dir = os.path.join(tmp, "archives")
            old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
            os.environ["BOTKO_TAX_ARCHIVE_DIR"] = archive_dir
            try:
                store = SQLiteStore(path)
                store.create_order_intent({
                    "client_order_id": "BKOOPEN", "instrument": "BTC-USDC",
                    "side": "buy", "requested_size": "0.02", "limit_price": "100",
                    "created_at_ms": 1759999999900, "source": "STRATEGY",
                    "strategy_id": "apex_612_rsi", "signal_candle_ts": "1759999999000",
                    "signal_id": "apex_612_rsi:BTC-USDC:1759999999000:BUY",
                })
                store.update_order_intent(
                    "BKOOPEN", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
                    order_id="opening", updated_at_ms=1759999999950,
                )
                store.update_order_intent(
                    "BKOOPEN", status="RECONCILED", order_id="opening",
                    updated_at_ms=1759999999990,
                )
                opening = normalize_okx_fill({
                    "instId": "BTC-USDC", "ordId": "opening", "clOrdId": "BKOOPEN",
                    "tradeId": "opening-fill", "side": "buy", "fillSz": "0.02",
                    "fillPx": "100", "fee": "0", "feeCcy": "USDC",
                    "fillTime": "1760000000000",
                }, instrument="BTC-USDC", order_id="opening", side="buy")
                store.insert_fill(opening)
                store.create_order_intent({
                    "client_order_id": "BKOFIBBUY", "instrument": "BTC-USDC",
                    "side": "buy", "requested_size": "0.005", "limit_price": "100",
                    "created_at_ms": 1760000000001, "source": "STRATEGY",
                    "strategy_id": "fibonacci", "signal_candle_ts": "1760000000001",
                    "signal_id": "fibonacci:BTC-USDC:1760000000001:BUY",
                })
                store.update_order_intent(
                    "BKOFIBBUY", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
                    order_id="fibonacci-opening", updated_at_ms=1760000000002,
                )
                store.update_order_intent(
                    "BKOFIBBUY", status="RECONCILED", order_id="fibonacci-opening",
                    updated_at_ms=1760000000003,
                )
                fibonacci_opening = normalize_okx_fill({
                    "instId": "BTC-USDC", "ordId": "fibonacci-opening", "clOrdId": "BKOFIBBUY",
                    "tradeId": "fibonacci-opening-fill", "side": "buy", "fillSz": "0.005",
                    "fillPx": "100", "fee": "0", "feeCcy": "USDC",
                    "fillTime": "1760000000001",
                }, instrument="BTC-USDC", order_id="fibonacci-opening", side="buy")
                store.insert_fill(fibonacci_opening)
                store.save_strategy_runtime_state(
                    "apex_612_rsi", "BTC-USDC",
                    {"last_trade_time": 1760000000.0, "last_buy_candle": "buy-candle",
                     "awaiting_fresh_buy": False, "rsi_was_below_buy": True},
                    1760000000000,
                )
                store.create_order_intent({
                    "client_order_id": "BKO-STRAT-SELL", "instrument": "BTC-USDC",
                    "side": "sell", "requested_size": "0.02", "limit_price": "100",
                    "created_at_ms": 1760000000100, "source": "STRATEGY",
                    "strategy_id": "apex_612_rsi", "signal_candle_ts": "1760000000100",
                    "signal_id": "apex_612_rsi:BTC-USDC:1760000000100:SELL",
                })
                store.update_order_intent(
                    "BKO-STRAT-SELL", status="ACKNOWLEDGED_PENDING_ACCOUNTING",
                    order_id="sell-order", updated_at_ms=1760000000200,
                )

                class PartialThenCompleteOKX:
                    complete = False

                    def require_account_allowed_usdc_spot_pair(self, instrument):
                        return instrument

                    def get_order(self, instrument, order_id):
                        rows = [self._fill("sell-fill-1", "0.01", "1760000001000")]
                        if self.complete:
                            rows.append(self._fill("sell-fill-2", "0.01", "1760000002000"))
                        return {"data": [{
                            "instId": instrument, "ordId": order_id,
                            "clOrdId": "BKO-STRAT-SELL", "side": "sell",
                            "state": "filled" if self.complete else "partially_filled",
                            "accFillSz": "0.02" if self.complete else "0.01",
                            "avgPx": "100", "cTime": "1760000000100", "uTime": "1760000002000",
                        }]}

                    def _fill(self, trade_id, quantity, timestamp):
                        return {
                            "instId": "BTC-USDC", "ordId": "sell-order",
                            "clOrdId": "BKO-STRAT-SELL", "tradeId": trade_id,
                            "side": "sell", "fillSz": quantity, "fillPx": "100",
                            "fee": "0", "feeCcy": "USDC", "fillTime": timestamp,
                        }

                    def get_fills_for_order(self, instrument, order_id):
                        rows = [self._fill("sell-fill-1", "0.01", "1760000001000")]
                        if self.complete:
                            rows.append(self._fill("sell-fill-2", "0.01", "1760000002000"))
                        return rows

                okx = PartialThenCompleteOKX()
                first = AccountingService(okx, store).sync_order("BTC-USDC", "sell-order")
                self.assertEqual(first["fills_inserted"], 1)
                self.assertEqual(PositionManager(store).get_position("BTC-USDC").quantity, Decimal("0.015"))
                state = store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
                self.assertFalse(state["awaiting_fresh_buy"])
                self.assertEqual(state["last_sell_candle"], "")

                # Recreate storage/accounting services around the same durable DB.
                restarted = SQLiteStore(path)
                okx.complete = True
                service = AccountingService(okx, restarted)
                final = service.sync_order("BTC-USDC", "sell-order")
                self.assertEqual(final["fills_inserted"], 1)
                replay = service.sync_order("BTC-USDC", "sell-order")
                self.assertEqual(replay["fills_inserted"], 0)
                self.assertEqual(PositionManager(restarted).get_position("BTC-USDC").quantity, Decimal("0.005"))
                state = restarted.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
                self.assertTrue(state["awaiting_fresh_buy"])
                self.assertFalse(state["rsi_was_below_buy"])
                self.assertEqual(state["last_sell_candle"], "1760000000100")
                self.assertEqual(state["last_trade_time"], 1760000002.0)
                with restarted.connect() as conn:
                    events = conn.execute(
                        "SELECT COUNT(*) FROM strategy_order_events WHERE client_order_id=? AND event_type='SELL'",
                        ("BKO-STRAT-SELL",),
                    ).fetchone()[0]
                self.assertEqual(events, 1)
            finally:
                if old_archive_dir is None:
                    os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                else:
                    os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir

    def test_order_sync_rejects_client_order_id_mismatch(self):
        client = Mock()
        client.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        client.get_order.return_value = {"data": [{
            "instId": "BTC-USDC", "ordId": "o1", "clOrdId": "BOTKOBUY1", "side": "buy",
            "state": "filled", "accFillSz": "0.01", "avgPx": "100",
        }]}
        client.get_fills_for_order.return_value = [{
            "instId": "BTC-USDC", "ordId": "o1", "clOrdId": "OTHERID", "tradeId": "t1",
            "side": "buy", "fillSz": "0.01", "fillPx": "100", "fee": "0",
            "feeCcy": "USDC", "fillTime": "1760000000000",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            with self.assertRaisesRegex(OKXError, "clOrdId"):
                service.sync_order("BTC-USDC", "o1")

    def test_order_sync_refuses_fill_aggregate_mismatch(self):
        client = Mock()
        client.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        client.get_order.return_value = {"data": [{
            "instId": "BTC-USDC", "ordId": "o1", "side": "buy", "state": "partially_filled",
            "accFillSz": "0.02", "avgPx": "100",
        }]}
        client.get_fills_for_order.return_value = [{
            "instId": "BTC-USDC", "ordId": "o1", "tradeId": "t1", "side": "buy",
            "fillSz": "0.01", "fillPx": "100", "fee": "0", "feeCcy": "USDC", "fillTime": "1760000000000",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            with self.assertRaisesRegex(OKXError, "does not match"):
                service.sync_order("BTC-USDC", "o1")

    def test_old_v05_database_schema_is_migrated(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.sqlite3")
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE orders (id INTEGER PRIMARY KEY, account_mode TEXT NOT NULL,
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, order_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL,
                    created_at_ms INTEGER, updated_at_ms INTEGER,
                    UNIQUE(exchange, account_mode, order_id), UNIQUE(exchange, account_mode, client_order_id));
                CREATE TABLE fills (id INTEGER PRIMARY KEY, account_mode TEXT NOT NULL,
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, order_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL, trade_id TEXT NOT NULL, side TEXT NOT NULL,
                    quantity TEXT NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL,
                    fee_currency TEXT NOT NULL, timestamp_ms INTEGER NOT NULL,
                    UNIQUE(exchange, account_mode, instrument, trade_id));
                CREATE TABLE accounting_events (id INTEGER PRIMARY KEY, event_type TEXT NOT NULL,
                    reference_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
                    UNIQUE(event_type, reference_id));
            """)
            conn.close()
            store = SQLiteStore(path)
            from contextlib import closing
            with closing(store.connect()) as migrated:
                fill_columns = {row[1] for row in migrated.execute("PRAGMA table_info(fills)")}
            self.assertTrue({"base_currency", "quote_currency", "net_base_qty", "rebate", "rebate_currency"}.issubset(fill_columns))

    def test_order_sync_rejects_instrument_not_allowed_for_account(self):
        client = Mock()
        client.require_account_allowed_usdc_spot_pair.side_effect = ValueError("not allowed")
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            with self.assertRaises(ValueError):
                service.sync_order("BTC-USDT", "o1")
        client.get_order.assert_not_called()

    def test_account_movements_sync_and_monthly_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
            os.environ["BOTKO_TAX_ARCHIVE_DIR"] = os.path.join(tmp, "tax_archives")
            try:
                store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
                client = Mock()
                client.get_asset_history_page.side_effect = [
                    {"data": [{"depId": "dep-1", "ccy": "USDC", "amt": "25", "state": "1", "type": "0", "ts": "1760000000000", "txId": "tx-dep"}]},
                    {"data": [{"wdId": "wd-1", "ccy": "USDC", "amt": "5", "fee": "0.1", "feeCcy": "USDC", "state": "2", "type": "0", "ts": "1760000001000", "txId": "tx-wd"}]},
                ]
                service = AccountingService(client, store)
                result = service.sync_account_movements(1000)
                self.assertEqual(result["seen"], 2)
                self.assertEqual(result["inserted"], 2)
                rows = store.list_movements()
                self.assertEqual({r["movement_type"] for r in rows}, {"DEPOSIT", "WITHDRAWAL"})
                self.assertIn("Movement ID", service.export_movements_csv("2025-10"))
                self.assertEqual(len(service.list_movement_archives()), 1)
            finally:
                if old_archive_dir is None:
                    os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                else:
                    os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir

    def test_recent_fills_sync_reconciles_each_order(self):
        client = Mock()
        client.get_fills_history_page.return_value = {"data": [
            {"instId": "BTC-USDC", "ordId": "o1", "billId": "b1", "tradeId": "t1"},
            {"instId": "BTC-USDC", "ordId": "o1", "billId": "b2", "tradeId": "t2"},
            {"instId": "ETH-USDT", "ordId": "o2", "billId": "b3", "tradeId": "t3"},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            service.sync_order = Mock(return_value={"fills_inserted": 2})
            result = service.sync_recent_fills(90)
            self.assertTrue(result["complete"])
            self.assertEqual(result["fills_seen"], 3)
            self.assertEqual(result["orders_seen"], 1)
            self.assertEqual(result["fills_inserted"], 2)
            service.sync_order.assert_called_once_with("BTC-USDC", "o1")


    def test_real_order_service_reconciles_partial_ioc_fill_into_position_ledger(self):
        from botko_engine.orders.service import OrderService
        from botko_engine.positions import PositionManager

        class FakeOKX:
            def require_account_allowed_usdc_spot_pair(self, instrument):
                if instrument.upper() != "BTC-USDC":
                    raise ValueError("pair not allowed")
                return "BTC-USDC"

            def get_instrument_rules(self, instrument):
                return {"lotSz": "0.001", "tickSz": "0.1", "minSz": "0.001", "minNotional": "1"}

            def get_balance(self, currency):
                return {"data": [{"details": [{"ccy": currency, "availBal": "100"}]}]}

            def place_limit_ioc_order(self, instrument, side, size, price, client_id):
                self.client_id = client_id
                self.size = size
                return {"code": "0", "data": [{"sCode": "0", "ordId": "ord-partial"}]}

            def get_order(self, instrument, order_id):
                return {"code": "0", "data": [{
                    "instId": instrument, "ordId": order_id, "clOrdId": self.client_id,
                    "side": "buy", "state": "canceled", "accFillSz": "0.005",
                    "avgPx": "1000", "fee": "-0.000005", "feeCcy": "BTC",
                    "cTime": "1760000000000", "uTime": "1760000001000",
                }]}

            def get_fills_for_order(self, instrument, order_id):
                return [{
                    "instId": instrument, "ordId": order_id, "clOrdId": self.client_id,
                    "tradeId": "trade-partial", "side": "buy", "fillSz": "0.005",
                    "fillPx": "1000", "fee": "-0.000005", "feeCcy": "BTC",
                    "fillTime": "1760000001000",
                }]

        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
            os.environ["BOTKO_TAX_ARCHIVE_DIR"] = os.path.join(tmp, "archives")
            try:
                okx = FakeOKX()
                accounting = AccountingService(okx, store)
                positions = PositionManager(store)
                orders = OrderService(okx, accounting, position_manager=positions,
                                      max_quote_per_order=Decimal("100"))
                result = orders.submit_limit_ioc(
                    instrument="BTC-USDC", side="buy", size="0.01", price="1000",
                    strategy_id="apex_612_rsi",
                    signal_candle_ts="1760000000000",
                    signal_id="apex_612_rsi:BTC-USDC:1760000000000:BUY",
                )
            finally:
                if old_archive_dir is None:
                    os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                else:
                    os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir

            self.assertEqual(result["intent_status"], "RECONCILED")
            self.assertEqual(result["accounting"]["status"], "canceled")
            self.assertEqual(store.get_order_intent(result["clOrdId"])["status"], "RECONCILED")
            self.assertEqual(len(store.get_fills_for_order("BTC-USDC", "ord-partial")), 1)
            intent = store.get_order_intent(result["clOrdId"])
            self.assertEqual(intent["source"], "STRATEGY")
            self.assertEqual(intent["signal_id"], "apex_612_rsi:BTC-USDC:1760000000000:BUY")
            runtime = store.load_strategy_runtime_state("apex_612_rsi")["BTC-USDC"]
            self.assertEqual(runtime["last_buy_candle"], "1760000000000")
            self.assertEqual(runtime["last_trade_time"], 1760000001.0)
            position = positions.get_position("BTC-USDC")
            self.assertEqual(position.quantity, Decimal("0.004995"))



    def test_real_order_service_sell_reconciles_base_and_quote_fee_inventory(self):
        """Exercise actual OrderService -> AccountingService -> SQLite -> PositionManager."""
        from botko_engine.orders.service import OrderService
        from botko_engine.positions import PositionManager

        for fee_currency, fee_value, expected_remaining in (
            ("BTC", "-0.00001", Decimal("0.00999")),
            ("USDC", "-0.01", Decimal("0.01")),
        ):
            with self.subTest(fee_currency=fee_currency), tempfile.TemporaryDirectory() as tmp:
                store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
                opening = normalize_okx_fill({
                    "instId": "BTC-USDC", "ordId": "opening", "clOrdId": "BKOOPEN",
                    "tradeId": "opening-fill", "side": "buy", "fillSz": "0.02",
                    "fillPx": "900", "fee": "0", "feeCcy": "USDC",
                    "fillTime": "1760000000000",
                }, instrument="BTC-USDC", order_id="opening", side="buy")
                store.insert_fill(opening)

                class FakeOKX:
                    client_id = None

                    def require_account_allowed_usdc_spot_pair(self, instrument):
                        if instrument.upper() != "BTC-USDC":
                            raise ValueError("pair not allowed")
                        return "BTC-USDC"

                    def get_instrument_rules(self, instrument):
                        return {"lotSz": "0.001", "tickSz": "0.1",
                                "minSz": "0.001", "minNotional": "1"}

                    def get_balance(self, currency):
                        return {"data": [{"details": [{"ccy": currency, "availBal": "1"}]}]}

                    def place_limit_ioc_order(self, instrument, side, size, price, client_id):
                        self.client_id = client_id
                        self.submitted_size = size
                        return {"code": "0", "data": [{"sCode": "0", "ordId": "sell-order"}]}

                    def get_order(self, instrument, order_id):
                        return {"code": "0", "data": [{
                            "instId": instrument, "ordId": order_id, "clOrdId": self.client_id,
                            "side": "sell", "state": "canceled", "accFillSz": "0.01",
                            "avgPx": "1000", "fee": fee_value, "feeCcy": fee_currency,
                            "cTime": "1760000001000", "uTime": "1760000002000",
                        }]}

                    def get_fills_for_order(self, instrument, order_id):
                        return [{
                            "instId": instrument, "ordId": order_id, "clOrdId": self.client_id,
                            "tradeId": "sell-fill-" + fee_currency, "side": "sell",
                            "fillSz": "0.01", "fillPx": "1000", "fee": fee_value,
                            "feeCcy": fee_currency, "fillTime": "1760000002000",
                        }]

                old_archive_dir = os.environ.get("BOTKO_TAX_ARCHIVE_DIR")
                os.environ["BOTKO_TAX_ARCHIVE_DIR"] = os.path.join(tmp, "archives")
                try:
                    okx = FakeOKX()
                    accounting = AccountingService(okx, store)
                    positions = PositionManager(store)
                    orders = OrderService(
                        okx, accounting, position_manager=positions,
                        max_quote_per_order=Decimal("100"),
                    )
                    result = orders.submit_limit_ioc(
                        instrument="BTC-USDC", side="sell", size="0.01", price="1000",
                    )
                finally:
                    if old_archive_dir is None:
                        os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                    else:
                        os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir

                self.assertEqual(result["intent_status"], "RECONCILED")
                self.assertEqual(result["accounting"]["fills_seen"], 1)
                self.assertEqual(store.get_order_intent(result["clOrdId"])["status"], "RECONCILED")
                self.assertEqual(Decimal(okx.submitted_size), Decimal("0.01"))
                self.assertEqual(positions.get_position("BTC-USDC").quantity, expected_remaining)


if __name__ == "__main__":
    unittest.main()
