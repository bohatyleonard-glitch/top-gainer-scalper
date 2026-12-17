import unittest
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from botko_engine.exit_order_coordinator import ExitOrderCoordinator


class ExitOrderCoordinatorTests(unittest.TestCase):
    NOW = 100_000

    def make_coordinator(self, *, quantity="0.02", protection_status="EXIT_SIGNAL_PENDING",
                         unresolved=None, intent_status="RECONCILED", remaining=None,
                         ticker=None, ticker_age_ms=0):
        position = SimpleNamespace(
            is_open=Decimal(quantity) > 0,
            quantity=Decimal(quantity),
        )
        after = Decimal(remaining) if remaining is not None else Decimal(quantity)

        class FakeProtection:
            def __init__(self):
                self.reconcile_calls = 0
                self.positions = SimpleNamespace(
                    get_position=lambda pair: SimpleNamespace(
                        is_open=after > 0, quantity=after,
                    ),
                    get_strategy_position=lambda strategy_id, pair: SimpleNamespace(
                        is_open=after > 0, quantity=after,
                    )
                )

            def reconcile(self, pair, strategy_id=None):
                self.reconcile_calls += 1
                return SimpleNamespace(status=protection_status, position=position)

        protection = FakeProtection()
        orders = Mock()
        orders.store.list_unresolved_order_intents.return_value = unresolved or []
        orders.store.get_exit_state.return_value = {
            "strategy_id": "apex_612_rsi", "instrument": "BTC-USDC",
            "entry_price": "100", "peak_price": "100", "active_stop_price": "97.45",
            "break_even_activated": 0, "trailing_activated": 0,
            "last_candle_ts": 90_000, "updated_at_ms": 95_000,
            "exit_pending": 1, "exit_reason": "Protective stop",
            "exit_attempts": 0, "last_exit_attempt_ms": 0,
        }
        orders.store.save_exit_state = Mock()
        orders.max_quote_per_order = Decimal("100")
        orders.okx.get_instrument_rules.return_value = {
            "lotSz": "0.001", "minSz": "0.001", "minNotional": "1",
        }
        orders.okx.get_ticker.return_value = ticker or {
            "code": "0",
            "data": [{"instId": "BTC-USDC", "bidPx": "1000", "ts": str(self.NOW - ticker_age_ms)}],
        }
        orders.submit_limit_ioc.return_value = {
            "intent_status": intent_status, "clOrdId": "BKO123", "ordId": "ord-1",
        }
        coordinator = ExitOrderCoordinator(
            protection_service=protection, order_service=orders,
            now_ms=lambda: self.NOW, max_ticker_age_ms=10_000,
        )
        return coordinator, protection, orders

    def test_pending_exit_execution_is_serialized_between_background_loops(self):
        coordinator, _, _ = self.make_coordinator()
        active = 0
        maximum_active = 0
        guard = threading.Lock()
        results = []

        def fake_execute(*, instrument, strategy_id=None):
            nonlocal active, maximum_active
            with guard:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.03)
            with guard:
                active -= 1
            return SimpleNamespace(status="SERIALIZED")

        coordinator._execute_pending_exit = fake_execute
        threads = [
            threading.Thread(
                target=lambda: results.append(
                    coordinator.execute_pending_exit(instrument="BTC-USDC", strategy_id="apex_612_rsi")
                )
            )
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)

        self.assertEqual(len(results), 2)
        self.assertEqual(maximum_active, 1)

    def test_requires_persisted_exit_signal_before_sell(self):
        coordinator, _, orders = self.make_coordinator(protection_status="RESTORED")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "NOT_READY")
        orders.okx.get_ticker.assert_not_called()
        orders.submit_limit_ioc.assert_not_called()

    def test_waits_for_existing_unresolved_order_intent(self):
        coordinator, _, orders = self.make_coordinator(unresolved=[{"client_order_id": "BKO-old"}])
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "WAIT_RECONCILIATION")
        orders.okx.get_ticker.assert_not_called()
        orders.submit_limit_ioc.assert_not_called()

    def test_submits_at_most_one_sell_using_fresh_okx_ticker(self):
        coordinator, _, orders = self.make_coordinator(quantity="0.02", remaining="0.01")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "EXIT_PARTIAL")
        self.assertEqual(result.remaining_position, Decimal("0.01"))
        orders.submit_limit_ioc.assert_called_once()
        kwargs = orders.submit_limit_ioc.call_args.kwargs
        self.assertEqual(kwargs["side"], "sell")
        self.assertEqual(Decimal(kwargs["size"]), Decimal("0.019"))
        self.assertEqual(kwargs["price"], "1000")
        self.assertEqual(kwargs["instrument"], "BTC-USDC")

    def test_strategy_protective_sell_carries_durable_signal_metadata(self):
        coordinator, _, orders = self.make_coordinator(quantity="0.02", remaining="0.01")
        result = coordinator.execute_pending_exit(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
        )
        self.assertEqual(result.status, "EXIT_PARTIAL")
        kwargs = orders.submit_limit_ioc.call_args.kwargs
        self.assertEqual(kwargs["strategy_id"], "apex_612_rsi")
        self.assertEqual(kwargs["signal_candle_ts"], "90000")
        self.assertIn("apex_612_rsi:BTC-USDC:PENDING_EXIT:90000:ATTEMPT:1:", kwargs["signal_id"])

    def test_strategy_exit_retry_uses_next_persisted_attempt_number(self):
        coordinator, _, orders = self.make_coordinator(quantity="0.02", remaining="0.02")
        orders.store.get_exit_state.return_value["exit_attempts"] = 1
        orders.store.get_exit_state.return_value["last_exit_attempt_ms"] = 80_000
        result = coordinator.execute_pending_exit(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
        )
        self.assertEqual(result.status, "EXIT_REMAINS")
        saved = orders.store.save_exit_state.call_args.args[0]
        self.assertEqual(saved.exit_attempts, 2)
        self.assertEqual(saved.last_exit_attempt_ms, self.NOW)
        signal_id = orders.submit_limit_ioc.call_args.kwargs["signal_id"]
        self.assertIn(":ATTEMPT:2:", signal_id)

    def test_strategy_exit_retry_stops_at_persisted_attempt_limit(self):
        coordinator, _, orders = self.make_coordinator()
        orders.store.get_exit_state.return_value["exit_attempts"] = 5
        result = coordinator.execute_pending_exit(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
        )
        self.assertEqual(result.status, "RETRY_LIMIT_REACHED")
        orders.submit_limit_ioc.assert_not_called()
        orders.store.save_exit_state.assert_not_called()

    def test_strategy_exit_retry_respects_persisted_backoff(self):
        coordinator, _, orders = self.make_coordinator()
        orders.store.get_exit_state.return_value["exit_attempts"] = 1
        orders.store.get_exit_state.return_value["last_exit_attempt_ms"] = self.NOW - 1_000
        result = coordinator.execute_pending_exit(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
        )
        self.assertEqual(result.status, "RETRY_BACKOFF")
        orders.submit_limit_ioc.assert_not_called()
        orders.store.save_exit_state.assert_not_called()

    def test_strategy_protective_sell_requires_persisted_pending_exit_state(self):
        coordinator, _, orders = self.make_coordinator()
        orders.store.get_exit_state.return_value = None
        result = coordinator.execute_pending_exit(
            instrument="BTC-USDC", strategy_id="apex_612_rsi",
        )
        self.assertEqual(result.status, "BLOCKED")
        orders.submit_limit_ioc.assert_not_called()

    def test_caps_each_step_to_configured_order_quote_limit(self):
        coordinator, _, orders = self.make_coordinator(quantity="1", remaining="1")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "EXIT_REMAINS")
        submitted_size = Decimal(orders.submit_limit_ioc.call_args.kwargs["size"])
        self.assertLessEqual(submitted_size * Decimal("1000"), Decimal("100"))

    def test_waits_when_acknowledged_order_is_not_reconciled(self):
        coordinator, _, orders = self.make_coordinator(
            quantity="0.02", intent_status="ACKNOWLEDGED_PENDING_ACCOUNTING",
        )
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "WAIT_RECONCILIATION")
        self.assertEqual(result.remaining_position, Decimal("0.02"))

    def test_flattened_fill_ledger_completes_and_retires_protection(self):
        coordinator, protection, orders = self.make_coordinator(quantity="0.02", remaining="0")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "EXIT_COMPLETE")
        self.assertEqual(protection.reconcile_calls, 2)
        orders.submit_limit_ioc.assert_called_once()

    def test_returns_dust_without_submitting_when_fee_reserve_falls_below_minimum(self):
        coordinator, _, orders = self.make_coordinator(quantity="0.001")
        result = coordinator.execute_pending_exit(instrument="BTC-USDC")
        self.assertEqual(result.status, "DUST_REMAINS")
        self.assertEqual(result.remaining_position, Decimal("0.001"))
        orders.submit_limit_ioc.assert_not_called()

    def test_rejects_stale_ticker(self):
        coordinator, _, orders = self.make_coordinator(ticker_age_ms=10_001)
        with self.assertRaisesRegex(ValueError, "stale"):
            coordinator.execute_pending_exit(instrument="BTC-USDC")
        orders.submit_limit_ioc.assert_not_called()

    def test_rejects_missing_or_ambiguous_ticker(self):
        for payload in ({"code": "0", "data": []},
                        {"code": "0", "data": [{"instId": "BTC-USDC", "bidPx": "1000", "ts": str(self.NOW)} ,
                                                {"instId": "BTC-USDC", "bidPx": "1001", "ts": str(self.NOW)}]}):
            coordinator, _, orders = self.make_coordinator(ticker=payload)
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "exactly one"):
                coordinator.execute_pending_exit(instrument="BTC-USDC")
            orders.submit_limit_ioc.assert_not_called()

    def test_rejects_ticker_for_another_instrument(self):
        coordinator, _, orders = self.make_coordinator(ticker={
            "code": "0", "data": [{"instId": "ETH-USDC", "bidPx": "1000", "ts": str(self.NOW)}],
        })
        with self.assertRaisesRegex(ValueError, "mismatch"):
            coordinator.execute_pending_exit(instrument="BTC-USDC")
        orders.submit_limit_ioc.assert_not_called()

    def test_rejects_bad_price_and_future_timestamp(self):
        for row in (
            {"instId": "BTC-USDC", "bidPx": "NaN", "ts": str(self.NOW)},
            {"instId": "BTC-USDC", "last": "1000", "ts": str(self.NOW + 5_001)},
        ):
            coordinator, _, orders = self.make_coordinator(ticker={"code": "0", "data": [row]})
            with self.subTest(row=row), self.assertRaises(ValueError):
                coordinator.execute_pending_exit(instrument="BTC-USDC")
            orders.submit_limit_ioc.assert_not_called()

    def test_rejects_non_usdc_pair_and_does_not_accept_external_price(self):
        coordinator, _, orders = self.make_coordinator()
        with self.assertRaisesRegex(ValueError, "USDC"):
            coordinator.execute_pending_exit(instrument="BTC-USDT")
        with self.assertRaises(TypeError):
            coordinator.execute_pending_exit(instrument="BTC-USDC", price="123")
        orders.submit_limit_ioc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
