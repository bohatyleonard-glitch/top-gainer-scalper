import json
import os
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

from botko_engine.storage.sqlite_store import SQLiteStore
from botko_engine.trading.strategy_profile import (
    HISTORY_KEY, PROFILE_KEY, StrategyProfile, clear_profile, load_history, load_profile, save_profile,
)


class StrategyProfileValidationTests(unittest.TestCase):
    def test_defaults_use_owner_recommended_values(self):
        with mock.patch.dict(os.environ, {"BOTKO_AUTO_INSTRUMENTS": "btc-usdc", "BOTKO_AUTO_ORDER_USDC": "20",
                                          "BOTKO_AUTO_TIMEFRAME": "15m", "BOTKO_AUTO_ENTRY_MODE": "A"}):
            profile = StrategyProfile.defaults()
        self.assertEqual(profile.instruments, ("BTC-USDC",))
        self.assertEqual(profile.order_usdc, "20")
        self.assertEqual((profile.rsi_buy1_level, profile.rsi_buy2_level, profile.rsi_buy3_level,
                          profile.rsi_sell_level), ("35", "40", "48", "70"))
        self.assertFalse(profile.rsi_sell_exit_enabled)
        self.assertEqual((profile.stop_loss_pct, profile.break_even_activation_pct, profile.break_even_reserve_pct,
                          profile.trailing_activation_pct, profile.trailing_gap_pct),
                         ("2.55", "1", "0.3", "1", "0.35"))
        self.assertEqual(profile.reentry_cooldown_sec, 120)

    def test_bad_values_are_rejected(self):
        base = StrategyProfile.from_dict({"instruments": ["BTC-USDC"]})
        bad = [
            {"rsi_buy2_level": "30"},                       # zones must increase
            {"rsi_sell_level": "50"},                       # sell above highest buy
            {"rsi_buy1_enabled": False, "rsi_buy2_enabled": False, "rsi_buy3_enabled": False},
            {"trailing_gap_pct": "0.8"},                    # gap >= activation sells at a loss
            {"break_even_reserve_pct": "0.6"},              # reserve > activation
            {"stop_loss_pct": "0"}, {"stop_loss_pct": "30"},
            {"order_usdc": "5000"}, {"order_usdc": "abc"},
            {"instruments": ["BTC-USDT"]}, {"instruments": ["BTC-USDC-SWAP"]},
            {"timeframe": "7m"}, {"entry_mode": "C"}, {"rsi_len": "1"},
            {"unknown_field": 1}, {"reentry_cooldown_sec": "1.5"},
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                StrategyProfile.from_dict(change, base=base)

    def test_market_filter_fields(self):
        base = StrategyProfile.from_dict({"instruments": ["BTC-USDC"]})
        self.assertFalse(base.mf_enabled)
        p = StrategyProfile.from_dict({"mf_enabled": True, "mf_timeframe": "30m", "mf_ema_len": "21"}, base=base)
        mf = p.market_filter_settings()
        self.assertTrue(mf.enabled)
        self.assertEqual((mf.timeframe, mf.ema_len), ("30m", 21))
        p4 = StrategyProfile.from_dict({"mf_timeframe": "4h", "mf_indicator": "hma"}, base=base)
        self.assertEqual((p4.mf_timeframe, p4.mf_indicator), ("4H", "HMA"))
        self.assertEqual(p4.market_filter_settings().indicator, "HMA")
        for change in ({"mf_timeframe": "2H"}, {"mf_indicator": "SMA"}, {"mf_ema_len": "2"}, {"mf_ema_len": "500"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                StrategyProfile.from_dict(change, base=base)

    def test_take_profit_fields(self):
        base = StrategyProfile.from_dict({"instruments": ["BTC-USDC"]})
        self.assertFalse(base.hma_take_profit_enabled or base.t3_take_profit_enabled or base.sar_take_profit_enabled)
        p = StrategyProfile.from_dict({"hma_take_profit_enabled": True, "hma_take_profit_pct": "1,5",
                                       "t3_take_profit_enabled": True, "t3_take_profit_pct": "2",
                                       "sar_take_profit_enabled": True, "sar_take_profit_pct": "1"}, base=base)
        self.assertEqual((p.hma_settings().take_profit_pct, p.hma_settings().take_profit_enabled), (1.5, True))
        self.assertEqual(p.t3_settings().take_profit_pct, 2.0)
        self.assertEqual(p.psar_settings().take_profit_pct, 1.0)
        for key in ("hma_take_profit_pct", "t3_take_profit_pct", "sar_take_profit_pct"):
            for bad in ("0.1", "60", "x"):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    StrategyProfile.from_dict({key: bad}, base=base)

    def test_disabled_zone_may_break_order(self):
        base = StrategyProfile.from_dict({"instruments": ["BTC-USDC"]})
        profile = StrategyProfile.from_dict({"rsi_buy2_enabled": False, "rsi_buy2_level": "10"}, base=base)
        self.assertFalse(profile.apex_settings().rsi_buy2_enabled)

    def test_mapping_to_engine_settings(self):
        profile = StrategyProfile.from_dict({"instruments": "eth-usdc, sol-usdc", "timeframe": "1h",
                                             "rsi_buy1_level": "30", "stop_loss_pct": "3",
                                             "entry_mode": "b", "rsi_smooth_type": "ema"})
        self.assertEqual(profile.instruments, ("ETH-USDC", "SOL-USDC"))
        self.assertEqual(profile.timeframe, "1H")
        apex = profile.apex_settings()
        self.assertEqual((apex.rsi_buy1_level, apex.entry_mode, apex.rsi_smooth_type), (30.0, "B", "EMA"))
        self.assertEqual(profile.exit_settings().stop_loss_pct, Decimal("3"))

    def test_storage_roundtrip_history_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(os.path.join(tmp, "p.sqlite3"))
            defaults, saved = load_profile(store)
            self.assertFalse(saved)
            new = StrategyProfile.from_dict({"instruments": ["ETH-USDC"], "rsi_sell_level": "75"}, base=defaults)
            changes = save_profile(store, new, defaults, 1000)
            self.assertIn("rsi_sell_level", changes)
            loaded, saved = load_profile(store)
            self.assertTrue(saved)
            self.assertEqual(loaded, new)
            self.assertEqual(load_history(store)[0]["changes"]["rsi_sell_level"], [defaults.rsi_sell_level, "75"])
            store.save_engine_settings({PROFILE_KEY: "{broken"}, 2000)
            self.assertFalse(load_profile(store)[1])
            clear_profile(store, 3000)
            self.assertFalse(load_profile(store)[1])
            self.assertTrue(json.loads(store.get_engine_settings()[HISTORY_KEY]))



if __name__ == "__main__":
    unittest.main()


def test_recommended_presets_are_valid_for_every_strategy():
    from botko_engine.trading.strategy_profile import RECOMMENDED, StrategyProfile
    assert set(RECOMMENDED) == {"APEX_RSI", "VOLUME_FIB", "PSAR", "HMA", "TREND_PULLBACK", "T3", "SWING_FIB"}
    base = StrategyProfile.defaults()
    for name, preset in RECOMMENDED.items():
        profile = StrategyProfile.from_dict({**base.as_dict(), **preset, "strategy": name}, base=base)
        profile.check_relations()
        assert profile.timeframe == preset["timeframe"]


def test_defaults_use_recommended_values():
    from botko_engine.trading.strategy_profile import StrategyProfile
    d = StrategyProfile.defaults()
    assert d.hma_len == 50 and d.vf_mode == "BREAKOUT" and d.sar_t3_filter is True
    assert d.rsi_sell_exit_enabled is False
