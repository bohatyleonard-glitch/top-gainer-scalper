import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from botko_engine.accounting import AccountingService, normalize_okx_fill
from botko_engine.accounting.fifo import calculate_fifo_realized_pnl
from botko_engine.exchanges.okx_client import OKXError
from botko_engine.storage.sqlite_store import SQLiteStore


class AccountingTests(unittest.TestCase):
    def test_recent_account_bills_diagnostics_reads_and_matches_local_fills(self):
        client = Mock()
        client.get_account_bills_recent_page.return_value = {"data": [
            {"billId": "b-1", "ts": "1797000000000", "ccy": "BTC", "balChg": "0.01",
             "type": "2", "subType": "1", "instId": "BTC-USDC", "ordId": "o-1", "tradeId": "t-1"},
            {"billId": "b-2", "ts": "1797000001000", "ccy": "USDC", "balChg": "-600",
             "type": "2", "subType": "2", "instId": "BTC-USDC", "ordId": "o-1", "tradeId": "t-2"},
        ]}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = [
            {"billId": "b-1", "ordId": "o-1", "tradeId": "t-1"},
            {"billId": "old-bill", "ordId": "old-order", "tradeId": "old-trade"},
        ]
        result = AccountingService(client, store).recent_account_bills_diagnostics()
        self.assertEqual(result["rows"], 2)
        self.assertEqual(result["pages_fetched"], 1)
        self.assertEqual(result["by_currency"]["BTC"]["balance_change_sum"], "0.01")
        self.assertEqual(result["by_currency"]["USDC"]["balance_change_sum"], "-600")
        self.assertEqual(result["matched_local_fills"]["matched_bill_id_rows"], 1)
        self.assertEqual(result["matched_local_fills"]["matched_order_id_rows"], 1)
        self.assertEqual(result["matched_local_fills"]["matched_trade_id_rows"], 1)
        self.assertEqual(client.get_account_bills_recent_page.call_args.kwargs, {"after": None, "limit": 100})

    def test_recent_account_bills_reconciles_by_instrument_order_and_trade(self):
        client = Mock()
        client.get_account_bills_recent_page.return_value = {"data": [
            {"billId": "buy-base", "ts": "1797000000000", "ccy": "BTC", "balChg": "0.01",
             "type": "2", "subType": "1", "instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1"},
            {"billId": "buy-quote", "ts": "1797000000000", "ccy": "USDC", "balChg": "-600",
             "type": "2", "subType": "2", "instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1"},
            {"billId": "other-instrument", "ts": "1797000001000", "ccy": "ETH", "balChg": "1",
             "type": "2", "subType": "1", "instId": "ETH-USDC", "ordId": "order-2", "tradeId": "trade-1"},
        ]}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = [
            {"instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1", "billId": "buy-base"},
            {"instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1", "billId": "buy-base"},
            {"instId": "BTC-USDC", "ordId": "order-missing", "tradeId": "trade-missing"},
        ]

        result = AccountingService(client, store).recent_account_bills_diagnostics()
        reconciliation = result["trade_reconciliation"]
        matches = result["matched_local_fills"]
        self.assertEqual(reconciliation["okx_trade_groups"], 2)
        self.assertEqual(reconciliation["local_trade_groups"], 2)
        self.assertEqual(reconciliation["matched_trade_groups"], 1)
        self.assertEqual(reconciliation["okx_groups_without_local_fill"], 1)
        self.assertEqual(reconciliation["local_groups_without_okx_bill"], 1)
        self.assertEqual(reconciliation["okx_bill_rows_per_trade_group"], {"1": 1, "2": 1})
        self.assertEqual(reconciliation["groups_with_two_bill_rows"], 1)
        self.assertEqual(matches["local_rows_with_duplicate_compound_key"], 1)
        self.assertEqual(matches["matched_compound_trade_keys"], 1)


    def test_recent_account_bills_compares_fill_quantity_price_quote_and_base_fee(self):
        client = Mock()
        client.get_account_bills_recent_page.return_value = {"data": [
            {"billId": "base", "ccy": "BTC", "type": "2", "instId": "BTC-USDC",
             "ordId": "o-1", "tradeId": "t-1", "sz": "1", "px": "100",
             "fee": "-0.01", "balChg": "0.99"},
            {"billId": "quote", "ccy": "USDC", "type": "2", "instId": "BTC-USDC",
             "ordId": "o-1", "tradeId": "t-1", "sz": "100", "px": "100",
             "fee": "0", "balChg": "-100"},
        ]}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = [{
            "instId": "BTC-USDC", "ordId": "o-1", "tradeId": "t-1",
            "fillSz": "1", "fillPx": "100", "fee": "-0.01",
            "feeCcy": "BTC", "side": "buy",
        }]
        result = AccountingService(client, store).recent_account_bills_diagnostics()
        checks = result["fill_value_reconciliation"]
        self.assertEqual(checks["matched_groups_compared"], 1)
        self.assertEqual(checks["quantity_mismatches"], 0)
        self.assertEqual(checks["price_mismatches"], 0)
        self.assertEqual(checks["quote_value_mismatches"], 0)
        self.assertEqual(checks["fee_mismatches"], 0)
        self.assertEqual(checks["base_balance_change_mismatches"], 0)

    def test_recent_account_bills_reports_fill_value_mismatches_without_mutation(self):
        client = Mock()
        client.get_account_bills_recent_page.return_value = {"data": [
            {"billId": "base", "ccy": "BTC", "type": "2", "instId": "BTC-USDC",
             "ordId": "o-1", "tradeId": "t-1", "sz": "1", "px": "100",
             "fee": "-0.01", "balChg": "0.99"},
            {"billId": "quote", "ccy": "USDC", "type": "2", "instId": "BTC-USDC",
             "ordId": "o-1", "tradeId": "t-1", "sz": "100", "px": "100",
             "fee": "0", "balChg": "-100"},
        ]}
        local = {"instId": "BTC-USDC", "ordId": "o-1", "tradeId": "t-1",
                 "fillSz": "1.1", "fillPx": "101", "fee": "-0.02",
                 "feeCcy": "BTC", "side": "buy"}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = [local]
        result = AccountingService(client, store).recent_account_bills_diagnostics()
        checks = result["fill_value_reconciliation"]
        self.assertEqual(checks["quantity_mismatches"], 1)
        self.assertEqual(checks["price_mismatches"], 1)
        self.assertEqual(checks["quote_value_mismatches"], 1)
        self.assertEqual(checks["fee_mismatches"], 1)
        self.assertEqual(checks["base_balance_change_mismatches"], 1)
        self.assertEqual(len(checks["examples"]), 5)
        store.list_accounting_discovery_fills.assert_called_once_with()

    def test_historical_account_bills_reconciliation_classifies_local_fill_windows(self):
        now_ms = int(__import__("time").time() * 1000)
        start_ms = now_ms - 10_000
        in_window_fill = {
            "instId": "BTC-USDC", "ordId": "order-in", "tradeId": "trade-in",
            "fillTime": str(now_ms - 1000),
        }
        outside_fill = {
            "instId": "ETH-USDC", "ordId": "order-old", "tradeId": "trade-old",
            "fillTime": str(now_ms - 120 * 24 * 60 * 60 * 1000),
        }
        bill_rows = [
            {"billId": "base-in", "ts": str(now_ms - 1000), "ccy": "BTC",
             "type": "2", "instId": "BTC-USDC", "ordId": "order-in", "tradeId": "trade-in"},
            {"billId": "quote-in", "ts": str(now_ms - 1000), "ccy": "USDC",
             "type": "2", "instId": "BTC-USDC", "ordId": "order-in", "tradeId": "trade-in"},
        ]
        client = Mock()
        client.get_account_bills_page.return_value = {"data": bill_rows}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = [in_window_fill, outside_fill]
        with patch("botko_engine.accounting.service.time.sleep"):
            result = AccountingService(client, store).historical_account_bills_reconciliation(
                start_ms=start_ms, end_ms=now_ms,
            )
        self.assertTrue(result["complete"])
        self.assertEqual(result["bill_rows"], 2)
        self.assertEqual(result["bill_trade_groups"], 1)
        self.assertEqual(result["local_trade_groups_total"], 2)
        self.assertEqual(result["local_trade_groups_in_scanned_window"], 1)
        self.assertEqual(result["local_trade_groups_outside_archive_window"], 1)
        self.assertEqual(result["matched_trade_groups"], 1)
        self.assertEqual(result["local_groups_in_window_without_okx_bill"], 0)
        self.assertEqual(result["local_groups_outside_window_without_okx_bill"], 1)
        call = client.get_account_bills_page.call_args.kwargs
        self.assertEqual(call["inst_type"], "SPOT")
        self.assertEqual(call["bill_type"], "2")
        self.assertIsNotNone(call["begin"])
        self.assertIsNotNone(call["end"])

    def test_historical_reconciliation_can_return_all_unmatched_bill_rows_read_only(self):
        now_ms = int(__import__("time").time() * 1000)
        start_ms = now_ms - 10_000
        bill_rows = [
            {"billId": "base-u1", "ts": str(now_ms - 1000), "ccy": "BTC",
             "type": "2", "subType": "1", "instId": "BTC-USDC",
             "ordId": "order-unmatched", "tradeId": "trade-unmatched",
             "sz": "0.01", "px": "60000", "fee": "-0.00001", "balChg": "0.00999"},
            {"billId": "quote-u1", "ts": str(now_ms - 1000), "ccy": "USDC",
             "type": "2", "subType": "1", "instId": "BTC-USDC",
             "ordId": "order-unmatched", "tradeId": "trade-unmatched",
             "sz": "-600", "px": "60000", "fee": "0", "balChg": "-600"},
        ]
        client = Mock()
        client.get_account_bills_page.return_value = {"data": bill_rows}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = []
        with patch("botko_engine.accounting.service.time.sleep"):
            result = AccountingService(client, store).historical_account_bills_reconciliation(
                start_ms=start_ms, end_ms=now_ms, include_unmatched_details=True,
            )
        self.assertTrue(result["complete"])
        self.assertEqual(result["okx_groups_without_local_fill"], 1)
        self.assertEqual(result["okx_groups_without_local_fill_details_count"], 1)
        detail = result["okx_groups_without_local_fill_details"][0]
        self.assertEqual(detail["instId"], "BTC-USDC")
        self.assertEqual(detail["ordId"], "order-unmatched")
        self.assertEqual(detail["tradeId"], "trade-unmatched")
        self.assertEqual(len(detail["bill_rows"]), 2)
        self.assertEqual({row["billId"] for row in detail["bill_rows"]}, {"base-u1", "quote-u1"})
        store.list_accounting_discovery_fills.assert_called_once_with()

    def test_historical_account_bills_reconciliation_returns_safe_continuation(self):
        now_ms = int(__import__("time").time() * 1000)
        start_ms = now_ms - 2 * 60 * 60 * 1000
        client = Mock()
        client.get_account_bills_page.return_value = {"data": [
            {"billId": "bill-hour-1", "ts": str(start_ms + 1000), "ccy": "BTC",
             "type": "2", "instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1"},
        ]}
        store = Mock()
        store.list_accounting_discovery_fills.return_value = []
        with patch("botko_engine.accounting.service.time.sleep"):
            result = AccountingService(client, store).historical_account_bills_reconciliation(
                start_ms=start_ms, end_ms=now_ms, max_total_pages=1,
            )
        self.assertFalse(result["complete"])
        self.assertEqual(result["pages_fetched"], 1)
        self.assertEqual(result["next_start_ms"], start_ms + 60 * 60 * 1000)
        self.assertEqual(result["bill_rows"], 1)
        self.assertEqual(client.get_account_bills_page.call_count, 1)

    def test_account_bills_archive_paginates_btc_and_eth_separately(self):
        client = Mock()
        btc_rows = [{"billId": f"btc-{i}", "ts": "1797000000000", "ccy": "BTC", "balChg": "0.5", "type": "1", "subType": "1"} for i in range(100)]
        btc_last = [{"billId": "btc-last", "ts": "1796000000000", "ccy": "BTC", "balChg": "-0.1", "type": "2", "subType": "1"}]
        eth_rows = [{"billId": "eth-1", "ts": "1796000000000", "ccy": "ETH", "balChg": "1.25", "type": "1", "subType": "1"}]
        client.get_account_bills_page.side_effect = [
            {"data": btc_rows}, {"data": btc_last}, {"data": eth_rows},
        ]
        service = AccountingService(client, None)
        rows = service.fetch_account_bills_archive()
        self.assertEqual(len(rows), 102)
        self.assertEqual(client.get_account_bills_page.call_count, 3)
        calls = client.get_account_bills_page.call_args_list
        self.assertEqual(calls[0].kwargs["ccy"], "BTC")
        self.assertEqual(calls[1].kwargs["after"], "btc-99")
        self.assertEqual(calls[2].kwargs["ccy"], "ETH")
        self.assertEqual(calls[2].kwargs["after"], None)

        summary_client = Mock()
        summary_client.get_account_bills_page.side_effect = [{"data": btc_last}, {"data": eth_rows}]
        summary = AccountingService(summary_client, None).account_bills_diagnostics()
        self.assertEqual(summary["rows"], 2)
        self.assertEqual(summary["btc_eth_rows"]["BTC"]["balance_change_sum"], "-0.1")
        self.assertEqual(summary["btc_eth_rows"]["ETH"]["balance_change_sum"], "1.25")

        export_client = Mock()
        export_client.get_account_bills_page.side_effect = [{"data": btc_last}, {"data": eth_rows}]
        exported = AccountingService(export_client, None).export_account_bills_archive_csv()
        self.assertIn("billId", exported)
        self.assertIn("_botko_currency_filter", exported)

    def test_raw_accounting_discovery_export_keeps_original_okx_rows_after_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            raw = {
                "instId": "BTC-USDC", "ordId": "order-1", "tradeId": "trade-1",
                "clOrdId": "", "side": "buy", "fillSz": "0.01", "fillPx": "60000",
                "fee": "-0.00001", "feeCcy": "BTC", "fillTime": "1790000000000",
                "billId": "bill-1",
            }
            store.enqueue_accounting_orders({("BTC-USDC", "order-1"): [raw]}, 1790000000000)
            store.mark_accounting_order_complete("BTC-USDC", "order-1", 1790000000001)
            service = AccountingService(None, store)

            rows = store.list_accounting_discovery_fills()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tradeId"], "trade-1")
            self.assertEqual(rows[0]["_botko_queue_status"], "COMPLETE")
            self.assertEqual(rows[0]["_botko_instrument"], "BTC-USDC")

            csv_text = service.export_accounting_discovery_csv()
            self.assertIn("trade-1", csv_text)
            self.assertIn("bill-1", csv_text)
            self.assertIn("_botko_queue_status", csv_text)

            summary = service.accounting_diagnostics_summary()
            self.assertEqual(summary["raw_discovery_fill_rows"], 1)
            self.assertEqual(summary["raw_btc_eth_before_2026_10_28"]["BTC-USDC"], 1)
            self.assertEqual(summary["queue"]["completed"], 1)
            self.assertEqual(summary["runtime_storage"]["database"]["integrity_check"], "ok")
            self.assertEqual(summary["runtime_storage"]["active_reservations"]["count"], 0)
            self.assertEqual(summary["runtime_storage"]["risk_settings"]["capital_usdc"], "1000")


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

    def test_zero_fill_live_order_remains_accounting_pending(self):
        client = Mock()
        client.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        client.get_order.return_value = {"data": [{
            "instId": "BTC-USDC", "ordId": "o-live", "clOrdId": "BKO_LIVE",
            "side": "buy", "state": "live", "accFillSz": "0", "avgPx": "0",
        }]}
        client.get_fills_for_order.return_value = []
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            result = service.sync_order("BTC-USDC", "o-live")
        self.assertFalse(result["complete"])
        self.assertEqual(result["status"], "live")
        self.assertEqual(result["fills_seen"], 0)

    def test_partial_fill_is_complete_only_after_terminal_cancel_state(self):
        client = Mock()
        client.require_account_allowed_usdc_spot_pair.return_value = "BTC-USDC"
        order = {
            "instId": "BTC-USDC", "ordId": "o-partial", "clOrdId": "BKO_PART",
            "side": "buy", "state": "partially_filled", "accFillSz": "0.01", "avgPx": "100",
        }
        client.get_order.return_value = {"data": [order]}
        client.get_fills_for_order.return_value = [{
            "instId": "BTC-USDC", "ordId": "o-partial", "clOrdId": "BKO_PART",
            "tradeId": "partial-fill", "side": "buy", "fillSz": "0.01", "fillPx": "100",
            "fee": "0", "feeCcy": "USDC", "fillTime": "1760000001000",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            pending = service.sync_order("BTC-USDC", "o-partial")
            self.assertFalse(pending["complete"])
            order["state"] = "canceled"
            completed = service.sync_order("BTC-USDC", "o-partial")
        self.assertTrue(completed["complete"])
        self.assertEqual(completed["status"], "canceled")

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
                self.assertEqual(result["deposits_raw_seen"], 1)
                self.assertEqual(result["withdrawals_raw_seen"], 1)
                self.assertEqual(result["deposits_pages"], 1)
                self.assertEqual(result["withdrawals_pages"], 1)
                self.assertEqual(result["deposits_state_counts"], {"1": 1})
                self.assertEqual(result["withdrawals_state_counts"], {"2": 1})
                self.assertEqual(result["deposits_eligible"], 1)
                self.assertEqual(result["withdrawals_eligible"], 1)
                self.assertEqual(result["deposits_in_window"], 1)
                self.assertEqual(result["withdrawals_in_window"], 1)
                rows = store.list_movements()
                self.assertEqual({r["movement_type"] for r in rows}, {"DEPOSIT", "WITHDRAWAL"})
                self.assertIn("Movement ID", service.export_movements_csv("2025-10"))
                self.assertEqual(len(service.list_movement_archives()), 1)
            finally:
                if old_archive_dir is None:
                    os.environ.pop("BOTKO_TAX_ARCHIVE_DIR", None)
                else:
                    os.environ["BOTKO_TAX_ARCHIVE_DIR"] = old_archive_dir

    def test_account_movements_diagnostics_distinguish_raw_from_eligible(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Mock()
            client.get_asset_history_page.side_effect = [
                {"data": [{"depId": "dep-pending", "ccy": "USDC", "amt": "10", "state": "0", "type": "0", "ts": "1760000000000"}]},
                {"data": [{"wdId": "wd-pending", "ccy": "USDC", "amt": "4", "fee": "0", "state": "1", "type": "0", "ts": "1760000001000"}]},
            ]
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            result = AccountingService(client, store).sync_account_movements(1000)
            self.assertEqual(result["deposits_raw_seen"], 1)
            self.assertEqual(result["withdrawals_raw_seen"], 1)
            self.assertEqual(result["deposits_state_counts"], {"0": 1})
            self.assertEqual(result["withdrawals_state_counts"], {"1": 1})
            self.assertEqual(result["deposits_eligible"], 0)
            self.assertEqual(result["withdrawals_eligible"], 0)
            self.assertEqual(result["seen"], 0)
            self.assertEqual(result["inserted"], 0)
            self.assertEqual(store.list_movements(), [])

    def test_recent_fills_sync_reconciles_each_order(self):
        client = Mock()
        client.get_fills_history_page.return_value = {"data": [
            {"instId": "BTC-USDC", "ordId": "o1", "billId": "b1", "tradeId": "t1"},
            {"instId": "BTC-USDC", "ordId": "o1", "billId": "b2", "tradeId": "t2"},
            {"instId": "ETH-USDT", "ordId": "o2", "billId": "b3", "tradeId": "t3"},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            service.sync_order = Mock(return_value={"complete": True, "fills_inserted": 2})
            result = service.sync_recent_fills(90)
            self.assertTrue(result["complete"])
            self.assertEqual(result["fills_seen"], 3)
            self.assertEqual(result["orders_seen"], 1)
            self.assertEqual(result["fills_inserted"], 2)
            self.assertEqual(service.sync_order.call_args.args, ("BTC-USDC", "o1"))
            self.assertIn("raw_fills", service.sync_order.call_args.kwargs)


    def test_recent_fills_sync_splits_saturated_time_window(self):
        calls = []
        full_page = [{
            "instId": "BTC-USDC", "ordId": "o-dense", "billId": f"b{i}", "tradeId": f"t{i}"
        } for i in range(100)]
        left_row = {"instId": "BTC-USDC", "ordId": "o-left", "billId": "left", "tradeId": "tl"}
        right_row = {"instId": "ETH-USDC", "ordId": "o-right", "billId": "right", "tradeId": "tr"}

        def pages(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"data": full_page}
            if len(calls) == 2:
                return {"data": [left_row]}
            return {"data": [right_row]}

        with tempfile.TemporaryDirectory() as tmp:
            client = Mock()
            client.get_fills_history_page.side_effect = pages
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            service.sync_order = Mock(return_value={"complete": True, "fills_inserted": 1})
            result = service.sync_recent_fills(days_back=1, max_pages=1)

        self.assertTrue(result["complete"])
        self.assertEqual(result["fills_seen"], 2)
        self.assertEqual(result["orders_seen"], 2)
        self.assertEqual(service.sync_order.call_count, 2)
        self.assertTrue(all("begin" in call and "end" in call for call in calls))
        self.assertEqual(int(calls[1]["end"]) + 1, int(calls[2]["begin"]))


    def test_recent_fills_sync_enforces_global_page_budget_and_reports_progress(self):
        full_page = [
            {"instId": "BTC-USDC", "ordId": "o-dense", "billId": f"b{i}", "tradeId": f"t{i}"}
            for i in range(100)
        ]
        progress = []
        with tempfile.TemporaryDirectory() as tmp:
            client = Mock()
            client.get_fills_history_page.return_value = {"data": full_page}
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            with self.assertRaisesRegex(OKXError, "total page safety limit"):
                service.sync_recent_fills(
                    days_back=1, max_pages=1, max_total_pages=1,
                    progress_callback=progress.append,
                )
        self.assertEqual(client.get_fills_history_page.call_count, 1)
        self.assertEqual(progress[0]["pages_fetched"], 1)
        self.assertEqual(progress[0]["fills_seen"], 100)


    def test_accounting_order_queue_survives_restart_and_tracks_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "db.sqlite3"))
            grouped = {
                ("BTC-USDC", "o1"): [{"tradeId": "t1", "ordId": "o1"}],
                ("ETH-USDC", "o2"): [{"tradeId": "t2", "ordId": "o2"}],
            }
            self.assertEqual(store.enqueue_accounting_orders(grouped, 1000), 2)
            batch = store.list_accounting_orders(1)
            self.assertEqual(len(batch), 1)
            self.assertEqual(batch[0]["fills"][0]["tradeId"], "t1")
            store.mark_accounting_order_failed("BTC-USDC", "o1", "temporary OKX error", 2000)
            summary = store.accounting_order_queue_summary()
            self.assertEqual(summary, {"total": 2, "completed": 0, "pending": 1, "failed": 1})
            store.mark_accounting_order_complete("ETH-USDC", "o2", 3000)
            self.assertEqual(store.accounting_order_queue_summary(),
                             {"total": 2, "completed": 1, "pending": 0, "failed": 1})
            self.assertEqual(store.accounting_order_queue_failures(1)[0]["last_error"], "temporary OKX error")

    def test_recent_fills_reconciliation_processes_resumable_batches(self):
        rows = [
            {"instId": "BTC-USDC", "ordId": "o1", "billId": "b1", "tradeId": "t1"},
            {"instId": "ETH-USDC", "ordId": "o2", "billId": "b2", "tradeId": "t2"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            client = Mock()
            client.get_fills_history_page.return_value = {"data": rows}
            service = AccountingService(client, SQLiteStore(os.path.join(tmp, "db.sqlite3")))
            service.sync_order = Mock(return_value={"complete": True, "fills_inserted": 1})
            first = service.sync_recent_fills(days_back=1, max_orders_per_run=1)
            self.assertFalse(first["complete"])
            self.assertEqual(first["orders_reconciled"], 1)
            self.assertEqual(first["orders_pending"], 1)
            second = service.sync_recent_fills(days_back=1, max_orders_per_run=1)
            self.assertTrue(second["complete"])
            self.assertEqual(second["orders_reconciled"], 2)
            self.assertEqual(second["orders_pending"], 0)
            self.assertEqual(service.sync_order.call_count, 2)
            self.assertIn("raw_fills", service.sync_order.call_args.kwargs)

    def test_fifo_multiple_buys_partial_sell_and_restart_replay(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"b1","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"100","fee":"-1","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
            {"instrument":"BTC-USDC","trade_id":"b2","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"200","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":2},
            {"instrument":"BTC-USDC","trade_id":"s1","side":"sell","quantity":"1.5","net_base_qty":"1.5",
             "price":"180","fee":"-0.9","fee_currency":"USDC","rebate":"0","timestamp_ms":3},
        ]
        first = calculate_fifo_realized_pnl(rows)
        replay = calculate_fifo_realized_pnl(list(rows))
        self.assertEqual(first, replay)
        self.assertEqual(first["BTC-USDC:s1"]["cost_basis_usdc"], "201.0")
        self.assertEqual(first["BTC-USDC:s1"]["realized_pnl_usdc"], "68.1")
        self.assertEqual(first["BTC-USDC:s1"]["status"], "CONFIRMED")

    def test_fifo_base_fee_uses_net_base_quantity(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"b1","side":"buy","quantity":"1","net_base_qty":"0.99",
             "price":"100","fee":"-0.01","fee_currency":"BTC","rebate":"0","timestamp_ms":1},
            {"instrument":"BTC-USDC","trade_id":"s1","side":"sell","quantity":"0.99","net_base_qty":"0.99",
             "price":"120","fee":"-0.1","fee_currency":"USDC","rebate":"0","timestamp_ms":2},
        ]
        result = calculate_fifo_realized_pnl(rows)["BTC-USDC:s1"]
        self.assertEqual(result["cost_basis_usdc"], "100")
        self.assertEqual(result["realized_pnl_usdc"], "18.70")

    def test_fifo_third_asset_fee_marks_pnl_incomplete(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"b1","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"100","fee":"-0.01","fee_currency":"OKB","rebate":"0","timestamp_ms":1},
            {"instrument":"BTC-USDC","trade_id":"s1","side":"sell","quantity":"1","net_base_qty":"1",
             "price":"120","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":2},
        ]
        result = calculate_fifo_realized_pnl(rows)["BTC-USDC:s1"]
        self.assertEqual(result["status"], "INCOMPLETE_THIRD_ASSET_FEE")
        self.assertEqual(result["realized_pnl_usdc"], "")

    def test_fifo_sell_without_known_inventory_is_not_given_fake_basis(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"s1","side":"sell","quantity":"1","net_base_qty":"1",
             "price":"120","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
        ]
        result = calculate_fifo_realized_pnl(rows)["BTC-USDC:s1"]
        self.assertEqual(result["status"], "INVENTORY_SHORTFALL")
        self.assertEqual(result["realized_pnl_usdc"], "")

    def test_fifo_same_timestamp_order_is_deterministic(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"b2","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"200","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
            {"instrument":"BTC-USDC","trade_id":"b1","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"100","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
            {"instrument":"BTC-USDC","trade_id":"s1","side":"sell","quantity":"1","net_base_qty":"1",
             "price":"150","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":2},
        ]
        self.assertEqual(calculate_fifo_realized_pnl(rows)["BTC-USDC:s1"]["cost_basis_usdc"], "100")


    def test_fifo_trade_ids_are_scoped_by_instrument(self):
        rows = [
            {"instrument":"BTC-USDC","trade_id":"same","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"100","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
            {"instrument":"ETH-USDC","trade_id":"same","side":"buy","quantity":"1","net_base_qty":"1",
             "price":"50","fee":"0","fee_currency":"USDC","rebate":"0","timestamp_ms":1},
        ]
        result = calculate_fifo_realized_pnl(rows)
        self.assertEqual(result["BTC-USDC:same"]["cost_basis_usdc"], "100")
        self.assertEqual(result["ETH-USDC:same"]["cost_basis_usdc"], "50")


    def test_tax_csv_includes_instrument_scoped_fifo_realized_pnl(self):
        rows = [{
            "instrument": "BTC-USDC", "trade_id": "sell-1", "order_id": "order-1",
            "client_order_id": "client-1", "side": "sell", "quantity": "1",
            "net_base_qty": "1", "price": "120", "fee": "-0.1",
            "fee_currency": "USDC", "rebate": "0", "rebate_currency": "",
            "timestamp_ms": 1760000000000,
        }]
        fifo = {"BTC-USDC:sell-1": {
            "cost_basis_usdc": "100", "realized_pnl_usdc": "19.9", "status": "CONFIRMED"
        }}
        service = AccountingService.__new__(AccountingService)
        csv_text = service._tax_csv(rows, fifo)
        self.assertIn("FIFO_Cost_Basis_USDC,Realized_PnL_USDC,PnL_Status", csv_text)
        self.assertIn("100,19.9,CONFIRMED", csv_text)
        self.assertIn("BTC-USDC:sell-1", csv_text)

    def test_tax_csv_transaction_ids_are_unique_across_instruments(self):
        rows = []
        for instrument in ("BTC-USDC", "ETH-USDC"):
            rows.append({
                "instrument": instrument, "trade_id": "same-okx-trade-id",
                "order_id": f"order-{instrument}", "client_order_id": "",
                "side": "buy", "quantity": "1", "net_base_qty": "1",
                "price": "10", "fee": "0", "fee_currency": "USDC",
                "rebate": "0", "rebate_currency": "", "timestamp_ms": 1760000000000,
            })
        service = AccountingService.__new__(AccountingService)
        csv_text = service._tax_csv(rows, {})
        self.assertIn("BTC-USDC:same-okx-trade-id", csv_text)
        self.assertIn("ETH-USDC:same-okx-trade-id", csv_text)
        self.assertEqual(csv_text.count("same-okx-trade-id"), 4)


    def test_orders_allow_reused_okx_client_order_id_across_distinct_ordids(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "db.sqlite3"))
            common = {
                "account_mode": "DEMO", "exchange": "OKX", "instrument": "DOGE-USDC",
                "client_order_id": "REUSED-CLIENT-ID", "side": "buy", "status": "filled",
                "acc_fill_sz": "10", "avg_px": "0.1",
            }
            store.upsert_order({**common, "order_id": "okx-order-1"})
            store.upsert_order({**common, "order_id": "okx-order-2"})
            from contextlib import closing
            with closing(store.connect()) as conn:
                rows = conn.execute(
                    "SELECT order_id, client_order_id FROM orders ORDER BY order_id"
                ).fetchall()
            self.assertEqual([row["order_id"] for row in rows], ["okx-order-1", "okx-order-2"])
            self.assertEqual([row["client_order_id"] for row in rows],
                             ["REUSED-CLIENT-ID", "REUSED-CLIENT-ID"])

    def test_legacy_orders_unique_client_id_constraint_is_migrated(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.sqlite3")
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY,
                    account_mode TEXT NOT NULL CHECK(account_mode = 'DEMO'),
                    exchange TEXT NOT NULL, instrument TEXT NOT NULL, order_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL CHECK(side IN ('buy','sell')), status TEXT NOT NULL,
                    created_at_ms INTEGER, updated_at_ms INTEGER,
                    acc_fill_sz TEXT NOT NULL DEFAULT '0', avg_px TEXT NOT NULL DEFAULT '0',
                    fee TEXT NOT NULL DEFAULT '0', fee_currency TEXT NOT NULL DEFAULT '',
                    last_synced_at_ms INTEGER,
                    UNIQUE(exchange, account_mode, order_id),
                    UNIQUE(exchange, account_mode, client_order_id)
                );
                INSERT INTO orders(account_mode,exchange,instrument,order_id,client_order_id,side,status)
                VALUES('DEMO','OKX','DOGE-USDC','old-ord','REUSED-ID','buy','filled');
            """)
            conn.close()
            store = SQLiteStore(path)
            store.upsert_order({
                "account_mode":"DEMO","exchange":"OKX","instrument":"DOGE-USDC",
                "order_id":"new-ord","client_order_id":"REUSED-ID","side":"buy","status":"filled"
            })
            from contextlib import closing
            with closing(store.connect()) as conn:
                rows = conn.execute("SELECT order_id FROM orders ORDER BY order_id").fetchall()
            self.assertEqual([row["order_id"] for row in rows], ["new-ord", "old-ord"])


if __name__ == "__main__":
    unittest.main()
