import unittest
from types import SimpleNamespace
from unittest.mock import patch

import main


class AccountingReadinessTests(unittest.TestCase):
    NOW_MS = 1_800_000_000_000

    def ready_state(self):
        return {
            "account_connected": True,
            "last_accounting_sync_ms": self.NOW_MS - 1_000,
            "accounting_error": None,
            "order_intent_reconcile_error": None,
            "pending_order_intents": 0,
        }

    def check(self, state):
        fake_store = SimpleNamespace(list_unresolved_order_intents=lambda: [])
        with patch.object(main, "_runtime_status", state), patch.object(
            main, "_store", fake_store,
        ), patch("main.time.time", return_value=self.NOW_MS / 1000):
            return main._accounting_ready()

    def test_requires_a_successful_recent_accounting_sync(self):
        self.assertFalse(self.check({
            "last_accounting_sync_ms": None, "accounting_error": None,
            "order_intent_reconcile_error": None, "pending_order_intents": 0,
        }))

    def test_allows_orders_only_after_fresh_complete_reconciliation(self):
        self.assertTrue(self.check(self.ready_state()))

    def test_blocks_if_account_disconnects_after_recent_sync(self):
        state = self.ready_state()
        state["account_connected"] = False
        self.assertFalse(self.check(state))

    def test_blocks_while_any_order_intent_is_unresolved(self):
        state = self.ready_state()
        state["pending_order_intents"] = 1
        self.assertFalse(self.check(state))

    def test_blocks_persisted_unresolved_intent_even_if_runtime_cache_is_zero(self):
        state = self.ready_state()
        fake_store = SimpleNamespace(
            list_unresolved_order_intents=lambda: [{"client_order_id": "BKO-pending"}],
        )
        with patch.object(main, "_runtime_status", state), patch.object(
            main, "_store", fake_store,
        ), patch("main.time.time", return_value=self.NOW_MS / 1000):
            self.assertFalse(main._accounting_ready())

    def test_blocks_on_accounting_or_order_reconciliation_error(self):
        for key in ("accounting_error", "order_intent_reconcile_error"):
            state = self.ready_state()
            state[key] = "test failure"
            with self.subTest(key=key):
                self.assertFalse(self.check(state))

    def test_blocks_stale_or_future_accounting_sync(self):
        for timestamp in (self.NOW_MS - 30 * 60 * 1000 - 1, self.NOW_MS + 1):
            state = self.ready_state()
            state["last_accounting_sync_ms"] = timestamp
            with self.subTest(timestamp=timestamp):
                self.assertFalse(self.check(state))


if __name__ == "__main__":
    unittest.main()
