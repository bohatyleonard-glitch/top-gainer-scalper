import unittest
from unittest.mock import Mock, patch

import main
from pydantic import ValidationError
from botko_engine.risk import RiskLimits, RiskManager


class FakeStore:
    def __init__(self):
        self.saved = {}
    def save_strategy_config(self, strategy_id, config, updated_at_ms):
        self.saved[strategy_id] = dict(config)
    def get_strategy_config(self, strategy_id):
        return self.saved.get(strategy_id)


class RiskSettingsApiTests(unittest.TestCase):
    def test_risk_settings_update_persists_and_updates_order_cap(self):
        store = FakeStore()
        manager = RiskManager()
        orders = Mock()
        payload = main.RiskSettingsRequest(
            max_order_usdc="100", max_position_usdc="250",
            max_total_exposure_usdc="1000", max_open_positions=4,
            risk_per_trade_pct="1", usdc_reserve_pct="1",
        )
        with patch.object(main, "_store", store), patch.object(
            main, "_risk_manager", manager,
        ), patch.object(main, "_order_service", orders):
            result = main.update_risk_settings(payload, _="test-user")
            fetched = main.get_risk_settings(_="test-user")
        self.assertEqual(result["status"], "saved")
        self.assertEqual(manager.limits, RiskLimits(max_total_exposure_usdc="1000"))
        self.assertEqual(orders.max_quote_per_order, manager.limits.max_order_usdc)
        self.assertTrue(fetched["saved"])
        self.assertEqual(fetched["settings"]["max_total_exposure_usdc"], "1000")

    def test_custom_capital_and_maximum_parallel_positions_are_persisted(self):
        store = FakeStore()
        manager = RiskManager()
        orders = Mock()
        payload = main.RiskSettingsRequest(
            max_order_usdc="5000", max_position_usdc="5000",
            max_total_exposure_usdc="50000", max_open_positions=10,
            risk_per_trade_pct="1", usdc_reserve_pct="1",
        )
        with patch.object(main, "_store", store), patch.object(
            main, "_risk_manager", manager,
        ), patch.object(main, "_order_service", orders):
            result = main.update_risk_settings(payload, _="test-user")
            fetched = main.get_risk_settings(_="test-user")
        self.assertEqual(result["status"], "saved")
        self.assertEqual(fetched["settings"]["max_total_exposure_usdc"], "50000")
        self.assertEqual(fetched["settings"]["max_order_usdc"], "5000")
        self.assertEqual(fetched["settings"]["max_open_positions"], 10)
        self.assertEqual(orders.max_quote_per_order, manager.limits.max_order_usdc)

    def test_api_rejects_order_size_above_limit_and_more_than_ten_positions(self):
        with self.assertRaises(ValidationError):
            main.RiskSettingsRequest(max_order_usdc="5001")
        with self.assertRaises(ValidationError):
            main.RiskSettingsRequest(max_open_positions=11)

    def test_api_rejects_order_cap_not_in_dashboard_choices(self):
        store = FakeStore()
        manager = RiskManager()
        payload = main.RiskSettingsRequest(
            max_order_usdc="750", max_position_usdc="1000",
            max_total_exposure_usdc="2000",
        )
        with patch.object(main, "_store", store), patch.object(main, "_risk_manager", manager):
            with self.assertRaises(main.HTTPException) as ctx:
                main.update_risk_settings(payload, _="test-user")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(store.saved, {})

    def test_risk_limits_reject_more_than_ten_parallel_positions(self):
        with self.assertRaisesRegex(ValueError, "between 1 and 10"):
            RiskLimits(max_open_positions=11)

    def test_inconsistent_risk_caps_are_rejected_without_persistence(self):
        store = FakeStore()
        manager = RiskManager()
        payload = main.RiskSettingsRequest(
            max_order_usdc="500", max_position_usdc="250",
            max_total_exposure_usdc="1000",
        )
        with patch.object(main, "_store", store), patch.object(main, "_risk_manager", manager):
            with self.assertRaises(main.HTTPException) as ctx:
                main.update_risk_settings(payload, _="test-user")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(store.saved, {})
        self.assertEqual(manager.limits, RiskLimits())


if __name__ == "__main__":
    unittest.main()
