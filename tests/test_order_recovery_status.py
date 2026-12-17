import unittest
from unittest.mock import Mock

from main import unresolved_order_status


class UnresolvedOrderStatusTests(unittest.TestCase):
    def test_returns_pending_order_metadata(self):
        store = Mock()
        store.get_unresolved_order_intent.return_value = {
            "client_order_id": "BKO_PENDING", "instrument": "BTC-USDC",
            "side": "buy", "status": "UNKNOWN",
        }

        result = unresolved_order_status(store)

        self.assertEqual(result["client_order_id"], "BKO_PENDING")
        self.assertEqual(result["instrument"], "BTC-USDC")
        self.assertFalse(result["resolved"])

    def test_storage_error_is_reported_without_raising(self):
        store = Mock()
        store.get_unresolved_order_intent.side_effect = OSError("database unavailable")

        result = unresolved_order_status(store)

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["storage_error"], "OSError")
        self.assertFalse(result["resolved"])

    def test_missing_store_returns_none(self):
        self.assertIsNone(unresolved_order_status(None))


if __name__ == "__main__":
    unittest.main()
