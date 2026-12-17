import os
import unittest
from fastapi.testclient import TestClient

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
        self.assertIn('id="hma_enabled"', response.text)
        self.assertIn('id="hma_period"', response.text)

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

    def test_tax_export_requires_auth(self):
        response = self.client.get("/api/export-tax-csv")
        self.assertEqual(response.status_code, 401)

    def test_tax_archives_requires_auth(self):
        response = self.client.get("/api/tax-archives")
        self.assertEqual(response.status_code, 401)


    def test_fee_profile_endpoint_requires_auth(self):
        response = self.client.get("/api/account/fee-profile?instrument=BTC-USDC")
        self.assertEqual(response.status_code, 401)

    def test_fee_profile_endpoint_is_read_only_and_returns_demo_profile(self):
        original_client = main._client

        class FakeOKX:
            def __init__(self):
                self.calls = []

            def get_spot_fee_profile(self, instrument):
                self.calls.append(instrument)
                return {
                    "mode": "DEMO", "instrument": instrument, "fee_type": "0",
                    "fee_currency_policy": "received_currency",
                    "sizing_authorized": False,
                }

        fake = FakeOKX()
        main._client = fake
        try:
            response = self.client.get(
                "/api/account/fee-profile?instrument=btc-usdc", auth=self.auth,
            )
        finally:
            main._client = original_client

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mode"], "DEMO")
        self.assertEqual(response.json()["instrument"], "BTC-USDC")
        self.assertFalse(response.json()["sizing_authorized"])
        self.assertEqual(fake.calls, ["BTC-USDC"])


if __name__ == "__main__":
    unittest.main()
