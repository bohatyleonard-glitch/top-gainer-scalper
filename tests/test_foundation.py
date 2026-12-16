import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

from botko_engine.config import ConfigurationError, Settings
from botko_engine.core.models import ExecutionFill
from botko_engine.exchanges.okx_client import OKXClient
from botko_engine.storage.sqlite_store import SQLiteStore

class FoundationTests(unittest.TestCase):
    def test_strategy_config_persists_and_updates_in_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            self.assertIsNone(store.get_strategy_config("apex_612_rsi"))
            first = {"rsi_buy1_level": 35.0, "rsi_buy2_level": 40.0,
                     "rsi_buy3_level": 52.0, "rsi_sell_level": 70.0}
            store.save_strategy_config("apex_612_rsi", first, 1000)
            self.assertEqual(store.get_strategy_config("apex_612_rsi"), first)
            updated = {**first, "rsi_buy1_level": 34.5}
            store.save_strategy_config("apex_612_rsi", updated, 2000)
            self.assertEqual(store.get_strategy_config("apex_612_rsi"), updated)

    def test_live_mode_is_rejected(self):
        old = os.environ.get("BOTKO_MODE")
        os.environ["BOTKO_MODE"] = "LIVE"
        try:
            with self.assertRaises(ConfigurationError):
                Settings.from_env()
        finally:
            if old is None: os.environ.pop("BOTKO_MODE", None)
            else: os.environ["BOTKO_MODE"] = old

    def test_private_request_has_demo_header(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": []}
        session.request.return_value = response
        client = OKXClient(settings, session=session)
        client.get_balance()
        headers = session.request.call_args.kwargs["headers"]
        self.assertEqual(headers["x-simulated-trading"], "1")
        self.assertIn("OK-ACCESS-SIGN", headers)


    def test_eu_demo_domain_is_default(self):
        old_mode = os.environ.get("BOTKO_MODE")
        old_url = os.environ.get("OKX_DEMO_BASE_URL")
        os.environ["BOTKO_MODE"] = "DEMO"
        os.environ.pop("OKX_DEMO_BASE_URL", None)
        try:
            self.assertEqual(Settings.from_env().okx_base_url, "https://eea.okx.com")
        finally:
            if old_mode is None: os.environ.pop("BOTKO_MODE", None)
            else: os.environ["BOTKO_MODE"] = old_mode
            if old_url is None: os.environ.pop("OKX_DEMO_BASE_URL", None)
            else: os.environ["OKX_DEMO_BASE_URL"] = old_url

    def test_fills_history_paginates_and_deduplicates_trade_ids(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        first = Mock()
        first.json.return_value = {"code": "0", "data": [
            {"tradeId": "t1", "billId": "b1", "ordId": "o1"},
            {"tradeId": "t2", "billId": "b2", "ordId": "o1"},
        ]}
        second = Mock()
        second.json.return_value = {"code": "0", "data": [
            {"tradeId": "t2", "billId": "b2", "ordId": "o1"},
            {"tradeId": "t3", "billId": "b3", "ordId": "o1"},
        ]}
        third = Mock()
        third.json.return_value = {"code": "0", "data": []}
        session.request.side_effect = [first, second, third]
        client = OKXClient(settings, session=session)
        fills = client.get_fills_history(order_id="o1", limit=2)
        self.assertEqual([x["tradeId"] for x in fills], ["t1", "t2", "t3"])
        second_url = session.request.call_args_list[1].args[1]
        self.assertEqual(parse_qs(urlparse(second_url).query)["after"], ["b2"])
        self.assertEqual(session.request.call_args_list[1].kwargs["headers"]["x-simulated-trading"], "1")

    def test_fills_history_does_not_return_incomplete_pages(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": [
            {"tradeId": "t1", "billId": "b1"},
            {"tradeId": "t2", "billId": "b2"},
        ]}
        session.request.return_value = response
        client = OKXClient(settings, session=session)
        with self.assertRaisesRegex(Exception, "safety limit"):
            client.get_fills_history(limit=2, max_pages=1)


    def test_allowed_pairs_only_live_spot_with_usdc_quote(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
            {"instType": "SPOT", "instId": "ETH-USDC", "quoteCcy": "USDC", "state": "suspend"},
            {"instType": "SPOT", "instId": "BTC-USDT", "quoteCcy": "USDT", "state": "live"},
            {"instType": "SWAP", "instId": "BTC-USDC-SWAP", "quoteCcy": "USDC", "state": "live"},
        ]}
        session.request.return_value = response
        client = OKXClient(settings, session=session)
        self.assertEqual(client.get_allowed_usdc_spot_pairs(), frozenset({"BTC-USDC"}))
        self.assertTrue(client.is_allowed_usdc_spot_pair("btc-usdc"))
        self.assertFalse(client.is_allowed_usdc_spot_pair("ETH-USDC"))
        self.assertFalse(client.is_allowed_usdc_spot_pair("BTC-USDT"))

    def test_ticker_rejects_pair_outside_eea_usdc_allowlist(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        instruments = Mock()
        instruments.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        session.request.return_value = instruments
        client = OKXClient(settings, session=session)
        with self.assertRaisesRegex(ValueError, "not currently enabled"):
            client.get_ticker("BTC-USDT")
        self.assertEqual(session.request.call_count, 1)

    def test_ticker_uses_eea_usdc_allowlist_before_market_call(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        instruments = Mock()
        instruments.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        ticker = Mock()
        ticker.json.return_value = {"code": "0", "data": [{"instId": "BTC-USDC"}]}
        session.request.side_effect = [instruments, ticker]
        client = OKXClient(settings, session=session)
        self.assertEqual(client.get_ticker("BTC-USDC")["data"][0]["instId"], "BTC-USDC")
        self.assertTrue(session.request.call_args.args[1].endswith("/api/v5/market/ticker?instId=BTC-USDC"))

    def test_account_allowlist_requires_public_and_private_usdc_permission(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        public = Mock()
        public.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
            {"instType": "SPOT", "instId": "ETH-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        private = Mock()
        private.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "tradeQuoteCcyList": ["USDC"]},
            {"instType": "SPOT", "instId": "ETH-USDC", "quoteCcy": "USDC", "tradeQuoteCcyList": ["EUR"]},
            {"instType": "SPOT", "instId": "SOL-USDC", "quoteCcy": "USDC", "tradeQuoteCcyList": ["USDC"]},
        ]}
        session.request.side_effect = [public, private]
        client = OKXClient(settings, session=session)
        self.assertEqual(client.get_account_allowed_usdc_spot_pairs(), frozenset({"BTC-USDC"}))
        self.assertTrue(client.is_account_allowed_usdc_spot_pair("btc-usdc"))
        self.assertFalse(client.is_account_allowed_usdc_spot_pair("ETH-USDC"))
        self.assertFalse(client.is_account_allowed_usdc_spot_pair("SOL-USDC"))
        private_headers = session.request.call_args_list[1].kwargs["headers"]
        self.assertEqual(private_headers["x-simulated-trading"], "1")
        self.assertEqual(session.request.call_args_list[1].args[1],
                         "https://eea.okx.com/api/v5/account/instruments?instType=SPOT")

    def test_account_allowlist_fails_closed_when_quote_permissions_missing(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        public = Mock()
        public.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        private = Mock()
        private.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC"},
        ]}
        session.request.side_effect = [public, private]
        client = OKXClient(settings, session=session)
        self.assertEqual(client.get_account_allowed_usdc_spot_pairs(), frozenset())

    def test_account_allowlist_rejects_pair_not_enabled_for_account(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        public = Mock()
        public.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        private = Mock()
        private.json.return_value = {"code": "0", "data": []}
        session.request.side_effect = [public, private]
        client = OKXClient(settings, session=session)
        with self.assertRaisesRegex(ValueError, "not enabled for this OKX DEMO account"):
            client.require_account_allowed_usdc_spot_pair("BTC-USDC")


    def test_read_only_get_retries_transient_http_error(self):
        import requests
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        failed = Mock()
        failed.status_code = 503
        failed.raise_for_status.side_effect = requests.HTTPError("temporary")
        succeeded = Mock()
        succeeded.status_code = 200
        succeeded.json.return_value = {"code": "0", "data": [{"ts": "123"}]}
        session.request.side_effect = [failed, succeeded]
        client = OKXClient(settings, session=session, min_request_interval=0, max_retries=1)
        result = client.get_server_time()
        self.assertEqual(result["data"][0]["ts"], "123")
        self.assertEqual(session.request.call_count, 2)

    def test_health_check_reports_demo_eea_without_secrets(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"code": "0", "data": [{"ts": "1760000000000"}]}
        session.request.return_value = response
        client = OKXClient(settings, session=session, min_request_interval=0)
        result = client.health_check()
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "DEMO")
        self.assertEqual(result["region"], "EEA")
        self.assertNotIn("secret", str(result).lower())

    def test_health_check_returns_safe_failure_status(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        session.request.side_effect = __import__("requests").ConnectionError("offline")
        client = OKXClient(settings, session=session, min_request_interval=0, max_retries=0)
        result = client.health_check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["mode"], "DEMO")
        self.assertIn("offline", result["message"])

    def test_fill_requires_demo_and_trade_id(self):
        with self.assertRaises(ValueError):
            ExecutionFill("OKX", "LIVE", "BTC-USDC", "1", "c1", "t1", "buy", Decimal("1"), Decimal("10"), Decimal("0"), "USDC", 1)
        with self.assertRaises(ValueError):
            ExecutionFill("OKX", "DEMO", "BTC-USDT", "1", "c1", "", "buy", Decimal("1"), Decimal("10"), Decimal("0"), "USDT", 1)

    def test_fill_is_deduplicated_by_trade_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "botko.sqlite3"))
            fill = ExecutionFill("OKX", "DEMO", "BTC-USDC", "1", "c1", "trade-1", "buy", Decimal("0.1"), Decimal("100"), Decimal("0.01"), "USDC", 1000)
            self.assertTrue(store.insert_fill(fill))
            self.assertFalse(store.insert_fill(fill))
    def test_mutating_order_request_is_signed_with_body_and_never_retried(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": [{"ordId": "o1"}]}
        session.request.return_value = response
        client = OKXClient(settings, session=session, max_retries=5)
        body = {"instId": "BTC-USDC", "tdMode": "cash", "side": "buy", "ordType": "limit", "sz": "0.01", "px": "50000", "tif": "ioc", "clOrdId": "BKO1234567890"}
        result = client._request("POST", "/api/v5/trade/order", private=True, body=body)
        self.assertEqual(result["data"][0]["ordId"], "o1")
        self.assertEqual(session.request.call_count, 1)
        kwargs = session.request.call_args.kwargs
        self.assertEqual(kwargs["data"], __import__("json").dumps(body, separators=(",", ":"), ensure_ascii=False))
        self.assertEqual(kwargs["headers"]["x-simulated-trading"], "1")
        timestamp = kwargs["headers"]["OK-ACCESS-TIMESTAMP"]
        expected = client._signature(timestamp, "POST", "/api/v5/trade/order", kwargs["data"])
        self.assertEqual(kwargs["headers"]["OK-ACCESS-SIGN"], expected)

    def test_non_eea_okx_host_is_rejected(self):
        old_mode = os.environ.get("BOTKO_MODE")
        old_url = os.environ.get("OKX_DEMO_BASE_URL")
        os.environ["BOTKO_MODE"] = "DEMO"
        os.environ["OKX_DEMO_BASE_URL"] = "https://www.okx.com"
        try:
            with self.assertRaisesRegex(ConfigurationError, "EEA host"):
                Settings.from_env()
        finally:
            if old_mode is None: os.environ.pop("BOTKO_MODE", None)
            else: os.environ["BOTKO_MODE"] = old_mode
            if old_url is None: os.environ.pop("OKX_DEMO_BASE_URL", None)
            else: os.environ["OKX_DEMO_BASE_URL"] = old_url

    def test_asset_history_uses_private_demo_header(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": []}
        session.request.return_value = response
        client = OKXClient(settings, session=session)
        client.get_asset_history_page("deposit")
        args, kwargs = session.request.call_args
        self.assertEqual(args[1], "https://eea.okx.com/api/v5/asset/deposit-history?limit=100")
        self.assertEqual(kwargs["headers"]["x-simulated-trading"], "1")


    def test_spot_fee_profile_reads_demo_fee_type_and_current_fee_group(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        public = Mock()
        public.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC", "state": "live"},
        ]}
        account_instruments = Mock()
        account_instruments.json.return_value = {"code": "0", "data": [
            {"instType": "SPOT", "instId": "BTC-USDC", "quoteCcy": "USDC",
             "tradeQuoteCcyList": ["USDC"]},
        ]}
        account_config = Mock()
        account_config.json.return_value = {"code": "0", "data": [{"feeType": "1"}]}
        fee_rates = Mock()
        fee_rates.json.return_value = {"code": "0", "data": [{
            "instType": "SPOT", "feeGroup": [
                {"groupId": "1", "maker": "-0.0008", "taker": "-0.001"}
            ], "ts": "1760000000000",
        }]}
        session.request.side_effect = [public, account_instruments, account_config, fee_rates]
        client = OKXClient(settings, session=session, min_request_interval=0)
        profile = client.get_spot_fee_profile("BTC-USDC")
        self.assertEqual(profile["mode"], "DEMO")
        self.assertEqual(profile["fee_type"], "1")
        self.assertEqual(profile["fee_currency_policy"], "quote_currency")
        self.assertEqual(profile["sell_fee_currency_policy"], "quote_currency")
        self.assertEqual(profile["sell_fee_currency"], "USDC")
        self.assertFalse(profile["sizing_authorized"])
        self.assertEqual(profile["trade_fee"]["feeGroup"][0]["taker"], "-0.001")
        self.assertEqual(session.request.call_args_list[2].args[1],
                         "https://eea.okx.com/api/v5/account/config")
        self.assertEqual(session.request.call_args_list[3].args[1],
                         "https://eea.okx.com/api/v5/account/trade-fee?instType=SPOT&instId=BTC-USDC")
        for call in session.request.call_args_list[1:]:
            self.assertEqual(call.kwargs["headers"]["x-simulated-trading"], "1")

    def test_received_currency_fee_type_means_quote_fee_for_spot_sell(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        client = OKXClient(settings, session=Mock(), min_request_interval=0)
        client.require_account_allowed_usdc_spot_pair = Mock(return_value="ETH-USDC")
        client.get_account_config = Mock(return_value={"data": [{"feeType": "0"}]})
        client.get_spot_trade_fee_rates = Mock(return_value={"data": [{
            "instType": "SPOT", "maker": "-0.0008", "taker": "-0.001",
        }]})
        profile = client.get_spot_fee_profile("ETH-USDC")
        self.assertEqual(profile["fee_currency_policy"], "received_currency")
        self.assertEqual(profile["sell_fee_currency_policy"], "quote_currency")
        self.assertEqual(profile["sell_fee_currency"], "USDC")
        self.assertFalse(profile["sizing_authorized"])

    def test_account_config_rejects_unknown_fee_type(self):
        settings = Settings("DEMO", "https://eea.okx.com", "key", "secret", "pass", ":memory:")
        session = Mock()
        response = Mock()
        response.json.return_value = {"code": "0", "data": [{"feeType": "2"}]}
        session.request.return_value = response
        client = OKXClient(settings, session=session, min_request_interval=0)
        with self.assertRaisesRegex(Exception, "recognized SPOT feeType"):
            client.get_account_config()


if __name__ == "__main__":
    unittest.main()
