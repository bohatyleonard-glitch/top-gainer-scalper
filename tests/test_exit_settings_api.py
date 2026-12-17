import unittest
from unittest.mock import patch

import main
from botko_engine.exit_manager import ExitManager, ExitSettings


class FakeStore:
    def __init__(self):
        self.saved = {}
        self.updated_at = None
    def save_strategy_config(self, strategy_id, config, updated_at_ms):
        self.saved[strategy_id] = dict(config)
        self.updated_at = updated_at_ms
    def get_strategy_config(self, strategy_id):
        return self.saved.get(strategy_id)


class ExitSettingsApiTests(unittest.TestCase):
    def test_exit_settings_update_persists_and_applies_to_running_manager(self):
        store = FakeStore()
        manager = ExitManager()
        payload = main.ExitSettingsRequest(
            stop_loss_enabled=True, stop_loss_pct="2.55",
            candle_sl_enabled=True, candle_sl_lookback=2,
            break_even_enabled=True, break_even_activation_pct="0.5",
            break_even_reserve_pct="0.45",
            trailing_enabled=True, trailing_activation_pct="0.75",
            trailing_gap_pct="0.35",
        )
        with patch.object(main, "_store", store), patch.object(main, "_exit_manager", manager):
            result = main.update_exit_settings(payload, _="test-user")
            fetched = main.get_exit_settings(_="test-user")
        self.assertEqual(result["status"], "saved")
        self.assertEqual(manager.settings, ExitSettings(
            stop_loss_enabled=True, stop_loss_pct="2.55",
            candle_sl_enabled=True, candle_sl_lookback=2,
            break_even_enabled=True, break_even_activation_pct="0.5",
            break_even_reserve_pct="0.45",
            trailing_enabled=True, trailing_activation_pct="0.75",
            trailing_gap_pct="0.35",
        ))
        self.assertIn("botko_exit_settings", store.saved)
        self.assertTrue(fetched["saved"])
        self.assertEqual(fetched["settings"]["candle_sl_lookback"], 2)

    def test_invalid_exit_relationship_is_rejected_without_persisting(self):
        store = FakeStore()
        manager = ExitManager()
        payload = main.ExitSettingsRequest(
            break_even_activation_pct="0.5",
            break_even_reserve_pct="0.6",
        )
        with patch.object(main, "_store", store), patch.object(main, "_exit_manager", manager):
            with self.assertRaises(main.HTTPException) as ctx:
                main.update_exit_settings(payload, _="test-user")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(store.saved, {})
        self.assertEqual(manager.settings, ExitSettings())


if __name__ == "__main__":
    unittest.main()
