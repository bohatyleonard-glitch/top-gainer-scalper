import unittest

from main import accounting_sync_delay_seconds


class AccountingSyncSchedulingTests(unittest.TestCase):
    def test_pending_queue_retries_after_one_minute(self):
        self.assertEqual(
            accounting_sync_delay_seconds(sync_state="pending", pending=1503, failed=0),
            60,
        )

    def test_failed_sync_retries_after_one_minute(self):
        self.assertEqual(
            accounting_sync_delay_seconds(sync_state="error", pending=0, failed=0),
            60,
        )

    def test_completed_sync_uses_fifteen_minute_interval(self):
        self.assertEqual(
            accounting_sync_delay_seconds(sync_state="ok", pending=0, failed=0),
            900,
        )

    def test_missing_credentials_does_not_poll_aggressively(self):
        self.assertEqual(
            accounting_sync_delay_seconds(sync_state="waiting_credentials", pending=0, failed=0),
            900,
        )


if __name__ == "__main__":
    unittest.main()
