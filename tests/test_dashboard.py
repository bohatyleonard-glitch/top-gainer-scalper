import os
import tempfile
import unittest
from fastapi.testclient import TestClient
from botko_engine.storage.sqlite_store import SQLiteStore

os.environ["BOTKO_DASHBOARD_USER"] = "test-user"
os.environ["BOTKO_DASHBOARD_PASSWORD"] = "test-password-12345"

import main


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.auth = ("test-user", "test-password-12345")

    def test_dashboard_requires_auth(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 401)

    def test_dashboard_page(self):
        response = self.client.get("/", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertIn("BOTKO ENGINE", response.text)
        self.assertIn("DEMO ONLY", response.text)
        self.assertIn("Mesačné daňové archívy", response.text)
        self.assertIn("STIAHNUŤ OBCHODY CSV", response.text)
        self.assertIn("STIAHNUŤ POHYBY CSV", response.text)

    def test_optimizer_apply_sets_up_everything(self):
        html = self.client.get("/", auth=self.auth).text
        # POUŽIŤ fills amount / parallel / risk limits / compound from the simulation,
        # and ULOŽIŤ STRATÉGIU saves limits, profile and compound in one confirmation.
        self.assertIn("function opPlan()", html)
        self.assertIn("opPending=plan", html)
        self.assertIn("'/api/settings/risk',{method:'PUT'", html)
        self.assertIn("uloží sa všetko naraz", html)

    def test_advisor_apply_fills_the_tested_settings(self):
        html = self.client.get("/", auth=self.auth).text
        self.assertIn("function btApply(strategy)", html)
        self.assertIn("b.onclick=()=>btApply(x.strategy)", html)
        self.assertIn("Vyplnené presne podľa vyhodnotenia", html)

    def test_every_strategy_setting_has_a_help_tip(self):
        import re
        html = self.client.get("/", auth=self.auth).text
        self.assertIn("function addTips()", html)
        tips = set(re.findall(r"'((?:sp|cp|bt|op)-[a-z0-9_-]+|capital_usdc|max_[a-z_]+)':", html))
        ids = set(re.findall(r'id="([^"]+)"', html))
        self.assertFalse(tips - ids, "tip for a missing field")
        # Every strategy field has its own "i"; a number next to a checkbox (one "zone" row)
        # shares the checkbox's tip.
        zone_rows = [line for line in html.splitlines() if 'class="zone"' in line]
        for field in re.findall(r'<(?:input|select)[^>]*id="(sp-[a-z0-9_]+)"', html):
            row = next((line for line in zone_rows if f'id="{field}"' in line), "")
            if row and any(f'id="{t}"' in row for t in tips):
                continue
            self.assertIn(field, tips)

    def test_health_is_public_and_minimal(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "DEMO")

    def test_status_requires_auth(self):
        response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 401)

    def test_status_never_enables_trading(self):
        response = self.client.get("/api/status", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["trading_enabled"])

    def test_status_exposes_accounting_sync_diagnostics_without_credentials(self):
        response = self.client.get("/api/status", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn(payload["accounting_sync_state"], {
            "starting", "running", "ok", "error", "unavailable", "waiting_credentials"
        })
        self.assertIn("accounting_credentials_ready", payload)
        self.assertIsInstance(payload["accounting_credentials_ready"], bool)
        for key in (
            "accounting_last_attempt_ms", "accounting_last_success_ms",
            "accounting_last_duration_ms", "accounting_last_stage",
            "accounting_fills_seen", "accounting_orders_seen",
            "accounting_orders_reconciled", "accounting_movements_seen",
        ):
            self.assertIn(key, payload)
        self.assertNotIn("api_key", payload)
        self.assertNotIn("secret", payload)
        self.assertNotIn("passphrase", payload)

    def test_default_max_order_matches_one_thousand_usdc_baseline(self):
        old_store = main._store
        old_env = os.environ.pop("BOTKO_MAX_ORDER_USDC", None)
        main._store = None
        try:
            self.assertEqual(main.current_risk_settings()["max_order_usdc"], "1000")
        finally:
            main._store = old_store
            if old_env is not None:
                os.environ["BOTKO_MAX_ORDER_USDC"] = old_env

    def test_risk_settings_requires_auth(self):
        response = self.client.get("/api/settings/risk")
        self.assertEqual(response.status_code, 401)

    def test_runtime_storage_diagnostics_requires_auth(self):
        response = self.client.get("/api/runtime-storage-diagnostics")
        self.assertEqual(response.status_code, 401)

    def test_runtime_storage_diagnostics_returns_read_only_health_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "runtime.sqlite3"))
            store.save_engine_settings({
                "capital_usdc": "1000", "max_order_usdc": "500",
                "max_position_usdc": "700", "max_exposure_usdc": "900",
                "max_open_positions": "4",
            }, 1000)
            old_store = main._store
            main._store = store
            try:
                response = self.client.get("/api/runtime-storage-diagnostics", auth=self.auth)
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertTrue(payload["database"]["exists"])
                self.assertEqual(payload["database"]["integrity_check"], "ok")
                self.assertIn("wal_size_bytes", payload["database"])
                self.assertEqual(payload["active_reservations"]["count"], 0)
                self.assertEqual(payload["unresolved_order_intents"]["total"], 0)
                self.assertEqual(payload["risk_settings"]["capital_usdc"], "1000")
            finally:
                main._store = old_store

    def test_risk_settings_are_persisted_and_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "settings.sqlite3"))
            old_store = main._store
            main._store = store
            try:
                payload = {
                    "capital_usdc": "5000",
                    "max_order_usdc": "1200",
                    "max_position_usdc": "2000",
                    "max_exposure_usdc": "4500",
                    "max_open_positions": 4,
                }
                response = self.client.put("/api/settings/risk", auth=self.auth, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["risk_settings"]["max_order_usdc"], "1200")
                self.assertEqual(store.get_engine_settings()["capital_usdc"], "5000")
                fetched = self.client.get("/api/settings/risk", auth=self.auth)
                self.assertEqual(fetched.json()["max_order_usdc"], "1200")
            finally:
                main._store = old_store

    def test_risk_settings_reject_exposure_above_capital(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "settings.sqlite3"))
            old_store = main._store
            main._store = store
            try:
                response = self.client.put("/api/settings/risk", auth=self.auth, json={
                    "capital_usdc": "1000", "max_order_usdc": "500",
                    "max_position_usdc": "600", "max_exposure_usdc": "1200",
                    "max_open_positions": 4,
                })
                self.assertEqual(response.status_code, 400)
                self.assertIn("Celková expozícia", response.json()["detail"])
            finally:
                main._store = old_store

    def test_risk_settings_reject_order_above_position_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "settings.sqlite3"))
            old_store = main._store
            main._store = store
            try:
                response = self.client.put("/api/settings/risk", auth=self.auth, json={
                    "capital_usdc": "5000", "max_order_usdc": "1500",
                    "max_position_usdc": "1000", "max_exposure_usdc": "4000",
                    "max_open_positions": 4,
                })
                self.assertEqual(response.status_code, 400)
            finally:
                main._store = old_store

    def test_order_endpoint_is_locked_by_default(self):
        old = os.environ.get("BOTKO_ORDER_EXECUTION_ENABLED")
        os.environ["BOTKO_ORDER_EXECUTION_ENABLED"] = "0"
        try:
            response = self.client.post("/api/orders", auth=self.auth, json={
                "instrument": "BTC-USDC", "side": "BUY", "size": "0.001", "price": "50000",
                "confirmation": "BOTKO_DEMO_ORDER_CONFIRM",
            })
            self.assertEqual(response.status_code, 423)
        finally:
            if old is None:
                os.environ.pop("BOTKO_ORDER_EXECUTION_ENABLED", None)
            else:
                os.environ["BOTKO_ORDER_EXECUTION_ENABLED"] = old

    def test_autotrader_endpoints_require_auth(self):
        self.assertEqual(self.client.get("/api/autotrader").status_code, 401)
        self.assertEqual(self.client.post("/api/autotrader/enable", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/autotrader/disable", json={}).status_code, 401)

    def test_autotrader_enable_requires_exact_confirmation(self):
        response = self.client.post("/api/autotrader/enable", auth=self.auth,
                                    json={"confirmation": "yes please"})
        self.assertEqual(response.status_code, 400)

    def test_autotrader_status_and_kill_switch_are_always_available(self):
        status_response = self.client.get("/api/autotrader", auth=self.auth)
        self.assertEqual(status_response.status_code, 200)
        self.assertFalse(status_response.json()["active"])
        response = self.client.post("/api/autotrader/disable", auth=self.auth, json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "disabled")

    def test_dashboard_has_autotrader_kill_switch(self):
        response = self.client.get("/", auth=self.auth)
        self.assertIn("Automatické DEMO obchodovanie", response.text)
        self.assertIn("KILL SWITCH", response.text)
        self.assertIn("Nastavenia stratégie", response.text)

    def test_live_dashboard_requires_auth(self):
        self.assertEqual(self.client.get("/api/dashboard/live").status_code, 401)

    def test_live_dashboard_positions_trades_and_pnl(self):
        import time
        from decimal import Decimal
        from unittest import mock
        from botko_engine.core.models import ExecutionFill
        now = int(time.time() * 1000)
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "live.sqlite3"))
            rows = [("BTC-USDC", "buy", "0.001", "50000", "BKS1", now - 60_000),
                    ("ETH-USDC", "buy", "0.01", "3000", "BKS2", now - 50_000),
                    ("ETH-USDC", "sell", "0.01", "3100", "BKS3", now - 40_000),
                    ("SOL-USDC", "buy", "1", "100", "BKO4", now - 30_000),
                    ("XRP-USDC", "buy", "10", "1", "FOREIGN5", now - 20_000)]
            for i, (inst, side, qty, px, cid, ts) in enumerate(rows):
                store.insert_fill(ExecutionFill(
                    "OKX", "DEMO", inst, f"o{i}", cid + "X", str(100 + i), side, Decimal(qty), Decimal(px),
                    Decimal("0"), "USDC", ts, base_currency=inst.split("-")[0], quote_currency="USDC",
                    net_base_qty=Decimal(qty)))
            self.assertEqual(len(store.list_botko_fills()), 4)
            self.assertEqual(store.list_botko_fills(limit=2)[0]["client_order_id"], "BKO4X")
            prices = {"BTC-USDC": Decimal("51000"), "SOL-USDC": Decimal("90")}
            with mock.patch.object(main, "_store", store), \
                    mock.patch.object(main, "_ticker_last", lambda inst: prices.get(inst)):
                response = self.client.get("/api/dashboard/live", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["mode"], "DEMO")
        self.assertEqual(data["errors"], [])
        by_pair = {p["instrument"]: p for p in data["positions"]}
        self.assertEqual(set(by_pair), {"BTC-USDC", "SOL-USDC"})
        self.assertEqual(by_pair["BTC-USDC"]["owner"], "AUTO")
        self.assertEqual(by_pair["SOL-USDC"]["owner"], "MANUAL")
        self.assertEqual(Decimal(by_pair["BTC-USDC"]["unrealized_pnl_usdc"]), Decimal("1.00"))
        self.assertEqual(Decimal(by_pair["SOL-USDC"]["unrealized_pnl_usdc"]), Decimal("-10.00"))
        self.assertEqual(len(data["recent_trades"]), 4)
        self.assertEqual(Decimal(data["pnl"]["realized_total_usdc"]), Decimal("1.00"))
        self.assertEqual(Decimal(data["pnl"]["unrealized_usdc"]), Decimal("-9.00"))
        self.assertEqual(data["pnl"]["closed_sells"], 1)
        self.assertEqual(data["pnl"]["winning_sells"], 1)

    def test_split_sell_counts_once_and_shows_today_pnl(self):
        import time
        from decimal import Decimal
        from unittest import mock
        from botko_engine.core.models import ExecutionFill
        now = int(time.time() * 1000)
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "split.sqlite3"))
            # One BUY order, then one SELL order that filled in two pieces at a loss.
            rows = [("ord-b", "1", "buy", "10", "2", now - 60_000),
                    ("ord-s", "2", "sell", "6", "1.9", now - 1_000),
                    ("ord-s", "3", "sell", "4", "1.9", now - 1_000)]
            for order_id, trade_id, side, qty, px, ts in rows:
                store.insert_fill(ExecutionFill(
                    "OKX", "DEMO", "NIGHT-USDC", order_id, "BKS" + order_id, trade_id, side, Decimal(qty),
                    Decimal(px), Decimal("0"), "USDC", ts, base_currency="NIGHT", quote_currency="USDC",
                    net_base_qty=Decimal(qty)))
            with mock.patch.object(main, "_store", store), \
                    mock.patch.object(main, "_ticker_last", lambda inst: None):
                data = self.client.get("/api/dashboard/live", auth=self.auth).json()
        self.assertEqual(Decimal(data["pnl"]["realized_total_usdc"]), Decimal("-1.00"))
        self.assertEqual(Decimal(data["pnl"]["realized_today_usdc"]), Decimal("-1.00"))
        self.assertEqual(data["pnl"]["closed_sells"], 1)
        self.assertEqual(data["pnl"]["winning_sells"], 0)
        sells = [t for t in data["recent_trades"] if t["side"] == "SELL"]
        self.assertEqual(sorted(Decimal(t["realized_pnl_usdc"]) for t in sells), [Decimal("-0.6"), Decimal("-0.4")])

    def test_partial_sells_of_one_position_count_as_one_trade(self):
        import time
        from decimal import Decimal
        from unittest import mock
        from botko_engine.core.models import ExecutionFill
        now = int(time.time() * 1000)
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "rounds.sqlite3"))
            # Trade 1: buy 10, sell 4 (profit) in one order, sell 6 (loss) in another order -> 1 trade, net +0.2.
            # Trade 2: buy 5, sell 5 at a loss -> 1 losing trade.
            rows = [("b1", "1", "buy", "10", "2", now - 90_000),
                    ("s1", "2", "sell", "4", "2.5", now - 80_000),
                    ("s2", "3", "sell", "6", "1.7", now - 70_000),
                    ("b2", "4", "buy", "5", "2", now - 60_000),
                    ("s3", "5", "sell", "5", "1.9", now - 50_000)]
            for order_id, trade_id, side, qty, px, ts in rows:
                store.insert_fill(ExecutionFill(
                    "OKX", "DEMO", "NIGHT-USDC", order_id, "BKS" + order_id, trade_id, side, Decimal(qty),
                    Decimal(px), Decimal("0"), "USDC", ts, base_currency="NIGHT", quote_currency="USDC",
                    net_base_qty=Decimal(qty)))
            with mock.patch.object(main, "_store", store), \
                    mock.patch.object(main, "_ticker_last", lambda inst: None):
                data = self.client.get("/api/dashboard/live", auth=self.auth).json()
        self.assertEqual(data["pnl"]["closed_trades"], 2)
        self.assertEqual(data["pnl"]["winning_trades"], 1)
        self.assertEqual(data["pnl"]["win_rate_pct"], "50.0")

    def test_top_movers_endpoint(self):
        from unittest import mock
        self.assertEqual(self.client.get("/api/market/top-movers").status_code, 401)

        class Client:
            calls = 0

            def get_spot_tickers(self, demo=False):
                assert demo is False
                Client.calls += 1
                return {"data": [{"instId": "AAA-USDC", "last": "110", "open24h": "100", "volCcy24h": "900000"}]}

        main._top_movers_cache.clear()
        with mock.patch.object(main, "_client", Client()):
            bad = self.client.get("/api/market/top-movers?quote=BTC", auth=self.auth)
            self.assertEqual(bad.status_code, 400)
            data = self.client.get("/api/market/top-movers", auth=self.auth).json()
            self.client.get("/api/market/top-movers", auth=self.auth)
        self.assertEqual(data["gainers"][0]["instrument"], "AAA-USDC")
        self.assertEqual(Client.calls, 1)   # cached for 60 s
        main._top_movers_cache.clear()

    def test_backtest_endpoints_require_auth_and_validate(self):
        from unittest import mock
        self.assertEqual(self.client.get("/api/backtest").status_code, 401)
        self.assertEqual(self.client.post("/api/backtest/run", json={"days": 7}).status_code, 401)
        self.assertEqual(self.client.get("/api/backtest", auth=self.auth).json()["status"], "idle")
        with mock.patch.object(main, "_autotrader", None):
            self.assertEqual(self.client.post("/api/backtest/run", auth=self.auth, json={"days": 7}).status_code, 503)

    def test_optimizer_endpoints_require_auth(self):
        from unittest import mock
        self.assertEqual(self.client.get("/api/optimizer").status_code, 401)
        self.assertEqual(self.client.post("/api/optimizer/run", json={}).status_code, 401)
        self.assertEqual(self.client.get("/api/optimizer", auth=self.auth).json()["status"], "idle")
        with mock.patch.object(main, "_autotrader", None):
            self.assertEqual(self.client.post("/api/optimizer/run", auth=self.auth, json={}).status_code, 503)

    def test_backtest_runs_on_chosen_timeframe(self):
        from unittest import mock
        started = {}

        class FakeService:
            def __init__(self, client):
                pass

            def start(self, **kw):
                started.update(kw)
                return {"status": "running"}

        auto = mock.Mock()
        auto.config.timeframe = "15m"
        auto.strategies = {}
        with mock.patch.object(main, "_autotrader", auto), mock.patch.object(main, "_client", object()), \
                mock.patch.object(main, "_backtest_service", None), \
                mock.patch("botko_engine.backtest.service.BacktestService", FakeService), \
                mock.patch.object(main, "_scanner_pairs", lambda: ["BTC-USDC"]):
            r = self.client.post("/api/backtest/run", auth=self.auth, json={"days": 7, "timeframe": "1h"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual((started["timeframe"], started["bar"]), ("1H", "1H"))
            self.client.post("/api/backtest/run", auth=self.auth, json={"days": 7})
            self.assertEqual(started["timeframe"], "15m")
            bad = self.client.post("/api/backtest/run", auth=self.auth, json={"days": 7, "timeframe": "1m"})
            self.assertEqual(bad.status_code, 400)

    def test_risk_settings_daily_loss_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "settings.sqlite3"))
            old_store = main._store
            main._store = store
            try:
                base = {"capital_usdc": "5000", "max_order_usdc": "1000", "max_position_usdc": "2000",
                        "max_exposure_usdc": "4500", "max_open_positions": 4}
                self.assertEqual(main.current_risk_settings()["max_daily_loss_pct"], "3")
                response = self.client.put("/api/settings/risk", auth=self.auth,
                                           json={**base, "max_daily_loss_pct": "2,5"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(store.get_engine_settings()["max_daily_loss_pct"], "2.5")
                for bad in ("-1", "51", "abc"):
                    response = self.client.put("/api/settings/risk", auth=self.auth,
                                               json={**base, "max_daily_loss_pct": bad})
                    self.assertEqual(response.status_code, 400, bad)
                response = self.client.put("/api/settings/risk", auth=self.auth,
                                           json={**base, "max_daily_loss_pct": "0"})
                self.assertEqual(store.get_engine_settings()["max_daily_loss_pct"], "0")
            finally:
                main._store = old_store

    def test_daily_summary_sent_once_after_evening_hour(self):
        from datetime import datetime
        from unittest import mock
        from botko_engine.trading.daily import TZ

        class Notifier:
            configured = True

            def __init__(self):
                self.sent = []

            def notify(self, text):
                self.sent.append(text)
                return True

        notifier = Notifier()
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "s.sqlite3"))
            with mock.patch.object(main, "_store", store), mock.patch.object(main, "_notifier", notifier), \
                    mock.patch.object(main, "_autotrader", None), mock.patch.object(main, "_position_manager", None), \
                    mock.patch.object(main, "DAILY_SUMMARY_HOUR", 21):
                morning = datetime(2026, 12, 18, 20, 59, tzinfo=TZ).timestamp()
                evening = datetime(2026, 12, 18, 21, 1, tzinfo=TZ).timestamp()
                self.assertFalse(main.send_daily_summary_if_due(morning))
                self.assertTrue(main.send_daily_summary_if_due(evening))
                self.assertFalse(main.send_daily_summary_if_due(evening + 600))
                self.assertEqual(len(notifier.sent), 1)
                self.assertIn("Denný súhrn", notifier.sent[0])
                self.assertIn("2026-12-18", notifier.sent[0])
                next_day = datetime(2026, 12, 19, 21, 5, tzinfo=TZ).timestamp()
                self.assertTrue(main.send_daily_summary_if_due(next_day))

    def test_telegram_test_endpoint(self):
        from unittest import mock
        from botko_engine.notify.telegram import TelegramNotifier
        self.assertEqual(self.client.post("/api/telegram/test").status_code, 401)
        with mock.patch.object(main, "_notifier", TelegramNotifier("", "", start_thread=False)):
            self.assertEqual(self.client.post("/api/telegram/test", auth=self.auth).status_code, 400)
        sent = []
        ok = TelegramNotifier("tok", "1", start_thread=False,
                              post=lambda url, json, timeout: sent.append(json) or type("R", (), {"status_code": 200})())
        with mock.patch.object(main, "_notifier", ok):
            response = self.client.post("/api/telegram/test", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("tok", response.text)
        self.assertEqual(len(sent), 1)

    def test_strategy_profile_requires_auth(self):
        self.assertEqual(self.client.get("/api/strategy/profile").status_code, 401)
        self.assertEqual(self.client.put("/api/strategy/profile", json={}).status_code, 401)

    def test_strategy_profile_roundtrip_validation_and_reset(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "profile.sqlite3"))
            status = {**main._runtime_status, "pairs": ["BTC-USDC", "ETH-USDC", "SOL-USDC"]}
            with mock.patch.object(main, "_store", store), mock.patch.object(main, "_autotrader", None), \
                    mock.patch.object(main, "_runtime_status", status):
                got = self.client.get("/api/strategy/profile", auth=self.auth)
                self.assertEqual(got.status_code, 200)
                self.assertFalse(got.json()["saved"])
                self.assertEqual(got.json()["profile"]["rsi_buy1_level"], "35")
                bad = self.client.put("/api/strategy/profile", auth=self.auth,
                                      json={"profile": {"instruments": ["BTC-USDC"], "rsi_buy2_level": "20"}})
                self.assertEqual(bad.status_code, 400)
                not_allowed = self.client.put("/api/strategy/profile", auth=self.auth,
                                              json={"profile": {"instruments": ["XYZ-USDC"]}})
                self.assertEqual(not_allowed.status_code, 400)
                empty = self.client.put("/api/strategy/profile", auth=self.auth, json={"profile": {"instruments": []}})
                self.assertEqual(empty.status_code, 400)
                ok = self.client.put("/api/strategy/profile", auth=self.auth, json={"profile": {
                    "instruments": ["BTC-USDC", "ETH-USDC"], "stop_loss_pct": "3"}})
                self.assertEqual(ok.status_code, 200, ok.text)
                data = ok.json()
                self.assertTrue(data["saved"])
                self.assertIn("stop_loss_pct", data["changed"])
                self.assertEqual(data["profile"]["instruments"], ["BTC-USDC", "ETH-USDC"])
                self.assertEqual(len(data["history"]), 1)
                reset = self.client.put("/api/strategy/profile", auth=self.auth, json={"reset_to_defaults": True})
                self.assertEqual(reset.status_code, 400)  # defaults here have no pairs (no env) -> refused
                again = self.client.get("/api/strategy/profile", auth=self.auth).json()
                self.assertEqual(again["profile"]["stop_loss_pct"], "3")

    def test_scanner_endpoints(self):
        from unittest import mock
        self.assertEqual(self.client.get("/api/scanner").status_code, 401)
        self.assertEqual(self.client.post("/api/scanner/refresh").status_code, 401)
        with mock.patch.object(main, "_autotrader", None):
            data = self.client.get("/api/scanner", auth=self.auth).json()
            self.assertEqual((data["market_data"], data["execution"]), ("LIVE", "DEMO"))
            self.assertEqual(self.client.post("/api/scanner/refresh", auth=self.auth).status_code, 503)

    def test_tax_export_requires_auth(self):
        response = self.client.get("/api/export-tax-csv")
        self.assertEqual(response.status_code, 401)

    def test_tax_archives_requires_auth(self):
        response = self.client.get("/api/tax-archives")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()


class ManualOrderEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.auth = ("test-user", "test-password-12345")

    def test_manual_endpoints_require_auth_and_confirmation(self):
        body = {"instrument": "BTC-USDC", "usdc": "20", "confirmation": "WRONG_CONFIRM"}
        self.assertEqual(self.client.post("/api/manual/buy", json=body).status_code, 401)
        sell = {"instrument": "BTC-USDC", "owner": "AUTO", "confirmation": "WRONG_CONFIRM"}
        self.assertEqual(self.client.post("/api/manual/sell", json=sell).status_code, 401)
        self.assertEqual(self.client.post("/api/manual/buy", json=body, auth=self.auth).status_code, 400)
        self.assertEqual(self.client.post("/api/manual/sell", json=sell, auth=self.auth).status_code, 400)
        bad_owner = {**sell, "owner": "OTHER", "confirmation": "BOTKO_DEMO_MANUAL"}
        self.assertEqual(self.client.post("/api/manual/sell", json=bad_owner, auth=self.auth).status_code, 422)
