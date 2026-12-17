import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from botko_engine.risk import RiskLimits, RiskManager
from botko_engine.exit_manager import ExitManager
from botko_engine.strategy_execution import StrategyExecutionCoordinator, ExecutionBlocked


class FakeStrategy:
    def __init__(self, signal):
        self.signal = signal
    def refresh_runtime_state(self, instrument):
        return None
    def evaluate(self, instrument, timeframe):
        return dict(self.signal)


class FakePositions:
    def __init__(self, positions=None, strategy_position=None):
        self.positions = positions or []
        self.strategy_position = strategy_position or SimpleNamespace(
            instrument="AAA-USDC", quantity=Decimal("0"), is_open=False
        )
    def get_positions(self):
        return self.positions
    def get_strategy_position(self, strategy_id, instrument):
        return self.strategy_position
    def get_strategy_positions(self, strategy_id):
        return [self.strategy_position] if self.strategy_position.is_open else []
    def get_strategy_position_entry_timestamp_ms(self, strategy_id, instrument):
        return 1_700_000_000_000


class FakeOKX:
    def __init__(self, now=1_800_000_000_000):
        self.now = now
        self.ticker = {"code": "0", "data": [{
            "instId": "AAA-USDC", "askPx": "100", "bidPx": "99.5", "ts": str(now)
        }]}
        self.balance = {"code": "0", "data": [{"details": [
            {"ccy": "USDC", "availBal": "500", "cashBal": "500"}
        ]}]}
        self.rules = {"lotSz": "0.001", "minSz": "0.001", "minNotional": "1"}
    def require_account_allowed_usdc_spot_pair(self, pair):
        if pair != "AAA-USDC":
            raise ValueError("not allowed")
        return pair
    def get_ticker(self, pair):
        return {"code": "0", "data": [{**self.ticker["data"][0], "instId": pair}]}
    def get_balance(self, currency):
        return self.balance
    def get_instrument_rules(self, pair):
        return self.rules


class StrategyExecutionTests(unittest.TestCase):
    def make(self, signal, positions=None, strategy_position=None, limits=None):
        okx = FakeOKX()
        orders = Mock()
        orders.max_quote_per_order = Decimal("100")
        orders.submit_limit_ioc.return_value = {"mode": "DEMO", "intent_status": "RECONCILED"}
        manager = FakePositions(positions, strategy_position)
        risk = RiskManager(limits or RiskLimits(
            max_order_usdc=Decimal("100"), max_position_usdc=Decimal("250"),
            max_total_exposure_usdc=Decimal("1000"), max_open_positions=4,
            risk_per_trade_pct=Decimal("1"), usdc_reserve_pct=Decimal("1"),
        ))
        protection = Mock()
        protection.exits = ExitManager()
        protection.store.get_exit_state.return_value = {"exit_pending": 0}
        protection.mark_exit_pending.return_value = SimpleNamespace(status="EXIT_SIGNAL_PENDING")
        exit_orders = Mock()
        exit_orders.execute_pending_exit.return_value = SimpleNamespace(
            status="EXIT_PARTIAL", reason="Partial SELL reconciled",
            requested_size=Decimal("1.005"), remaining_position=Decimal("0.995"),
            order_result={"ordId": "ord-sell-1"},
        )
        coordinator = StrategyExecutionCoordinator(
            strategy=FakeStrategy(signal), order_service=orders, okx_client=okx,
            position_manager=manager, risk_manager=risk, protection_service=protection,
            exit_order_coordinator=exit_orders, now_ms=lambda: okx.now,
        )
        coordinator_test_doubles = (protection, exit_orders)
        return coordinator, orders, okx, manager, coordinator_test_doubles

    def test_decimal_floor_step_uses_round_down(self):
        from botko_engine.strategy_execution import _floor_step
        self.assertEqual(_floor_step(Decimal("1.239"), Decimal("0.01")), Decimal("1.23"))

    def test_buy_uses_fresh_ask_risk_limits_and_durable_signal_metadata(self):
        signal = {
            "buy": True, "sell": False, "signal": "BUY", "signal_candle_ts": "1700000000000",
            "signal_candle_confirmed": True, "buy_zone": "BUY1 (35)",
        }
        coordinator, orders, _, _, _ = self.make(signal)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BUY_SUBMITTED")
        kwargs = orders.submit_limit_ioc.call_args.kwargs
        self.assertEqual(kwargs["side"], "buy")
        self.assertEqual(kwargs["price"], "100")
        self.assertEqual(kwargs["size"], "1")
        self.assertEqual(kwargs["strategy_id"], "apex_612_rsi")
        self.assertIn("1700000000000", kwargs["signal_id"])

    def test_buy_is_blocked_if_protection_coordinator_is_missing(self):
        signal = {
            "buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
            "signal_candle_confirmed": True,
        }
        coordinator, orders, _, _, _ = self.make(signal)
        coordinator.protection = None
        coordinator.exit_orders = None
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BLOCKED")
        self.assertIn("protection", result[0]["error"].lower())
        orders.submit_limit_ioc.assert_not_called()

    def test_reconciled_buy_fill_initializes_protection_immediately(self):
        signal = {
            "buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
            "signal_candle_confirmed": True, "buy_zone": "BUY1 (35)",
        }
        open_position = SimpleNamespace(
            instrument="AAA-USDC", base_currency="AAA",
            quantity=Decimal("1"), is_open=True,
        )
        coordinator, orders, _, manager, doubles = self.make(
            signal, strategy_position=open_position,
        )
        protection, _ = doubles
        protection.store.get_exit_state.return_value = None
        protection.initialize_for_position.return_value = SimpleNamespace(
            status="RESTORED", reason="Initial stop persisted",
        )
        result = coordinator._submit_buy("AAA-USDC", signal)
        self.assertEqual(result["protection_status"], "RESTORED")
        protection.initialize_for_position.assert_called_once()
        kwargs = protection.initialize_for_position.call_args.kwargs
        self.assertEqual(kwargs["entry_timestamp_ms"], 1_700_000_000_000)

    def test_unconfirmed_signal_never_submits(self):
        signal = {"buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": False}
        coordinator, orders, _, _, _ = self.make(signal)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BLOCKED_UNCONFIRMED_SIGNAL")
        orders.submit_limit_ioc.assert_not_called()

    def test_monitor_only_never_submits_even_for_valid_buy(self):
        signal = {"buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": True}
        coordinator, orders, _, _, _ = self.make(signal)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=False)
        self.assertEqual(result[0]["action"], "MONITOR_ONLY")
        orders.submit_limit_ioc.assert_not_called()

    def test_risk_manager_blocks_when_position_limit_reached(self):
        signal = {"buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": True}
        other = SimpleNamespace(instrument="BBB-USDC", quantity=Decimal("1"), is_open=True)
        limits = RiskLimits(max_order_usdc=Decimal("100"), max_position_usdc=Decimal("250"),
                            max_total_exposure_usdc=Decimal("1000"), max_open_positions=1,
                            risk_per_trade_pct=Decimal("1"), usdc_reserve_pct=Decimal("1"))
        coordinator, orders, _, _, _ = self.make(signal, positions=[other], limits=limits)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BLOCKED")
        self.assertIn("Maximum number", result[0]["error"])
        orders.submit_limit_ioc.assert_not_called()

    def test_stale_ticker_blocks_buy(self):
        signal = {"buy": True, "signal": "BUY", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": True}
        coordinator, orders, okx, _, _ = self.make(signal)
        okx.ticker["data"][0]["ts"] = str(okx.now - 20_000)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BLOCKED")
        self.assertIn("stale", result[0]["error"])
        orders.submit_limit_ioc.assert_not_called()

    def test_sell_is_limited_to_strategy_inventory_and_fee_reserve(self):
        signal = {"sell": True, "signal": "SELL", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": True}
        position = SimpleNamespace(instrument="AAA-USDC", base_currency="AAA", quantity=Decimal("2"),
                                   is_open=True)
        coordinator, orders, _, _, doubles = self.make(signal, strategy_position=position)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "SELL_PENDING")
        protection, exit_orders = doubles
        protection.mark_exit_pending.assert_called_once()
        mark_kwargs = protection.mark_exit_pending.call_args.kwargs
        self.assertEqual(mark_kwargs["signal_candle_ts"], 1700000000000)
        exit_orders.execute_pending_exit.assert_called_once_with(
            instrument="AAA-USDC", strategy_id="apex_612_rsi",
        )
        orders.submit_limit_ioc.assert_not_called()

    def test_sell_without_confirmed_strategy_inventory_is_blocked(self):
        signal = {"sell": True, "signal": "SELL", "signal_candle_ts": "1700000000000",
                  "signal_candle_confirmed": True}
        coordinator, orders, _, _, _ = self.make(signal)
        result = coordinator.run_once(["AAA-USDC"], execution_enabled=True)
        self.assertEqual(result[0]["action"], "BLOCKED")
        orders.submit_limit_ioc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
