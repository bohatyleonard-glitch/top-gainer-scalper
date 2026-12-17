import unittest

from botko_engine.candle_replay import confirmed_candles_after_entry


def row(ts, high="101", low="99", confirm="1"):
    return [str(ts), "100", high, low, "1", "100", "100", "0", confirm]


class ConfirmedCandleReplayTests(unittest.TestCase):
    def test_skips_candle_containing_fill_and_returns_later_confirmed_candles_oldest_first(self):
        payload = {"code": "0", "data": [
            row(1_800_000), row(900_000), row(100_000), row(2_700_000, confirm="0")
        ]}
        candles = confirmed_candles_after_entry(
            payload, entry_timestamp_ms=1_000_000, interval_ms=900_000,
        )
        self.assertEqual([c["timestamp_ms"] for c in candles], [1_800_000])

    def test_fill_exactly_at_candle_open_can_use_that_whole_candle(self):
        candles = confirmed_candles_after_entry(
            {"code": "0", "data": [row(900_000)]},
            entry_timestamp_ms=900_000, interval_ms=900_000,
        )
        self.assertEqual([c["timestamp_ms"] for c in candles], [900_000])

    def test_resumes_only_after_last_processed_candle(self):
        candles = confirmed_candles_after_entry(
            {"code": "0", "data": [row(2_700_000), row(1_800_000), row(900_000)]},
            entry_timestamp_ms=1, last_processed_timestamp_ms=900_000,
            interval_ms=900_000,
        )
        self.assertEqual([c["timestamp_ms"] for c in candles], [1_800_000, 2_700_000])

    def test_fails_closed_when_required_history_was_truncated(self):
        with self.assertRaisesRegex(ValueError, "does not cover"):
            confirmed_candles_after_entry(
                {"code": "0", "data": [row(2_700_000), row(3_600_000)]},
                entry_timestamp_ms=900_000, interval_ms=900_000,
            )

    def test_fails_closed_on_gap_in_candle_history(self):
        with self.assertRaisesRegex(ValueError, "Gap"):
            confirmed_candles_after_entry(
                {"code": "0", "data": [row(2_700_000), row(900_000)]},
                entry_timestamp_ms=900_000, interval_ms=900_000,
            )

    def test_rejects_malformed_or_ambiguous_candle_rows(self):
        for rows in ([row(900_000), row(900_000)], [["bad"]]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                confirmed_candles_after_entry(
                    {"code": "0", "data": rows},
                    entry_timestamp_ms=900_000, interval_ms=900_000,
                )

    def test_no_candle_after_entry_returns_empty(self):
        candles = confirmed_candles_after_entry(
            {"code": "0", "data": [row(100_000)]},
            entry_timestamp_ms=900_000, interval_ms=900_000,
        )
        self.assertEqual(candles, [])


if __name__ == "__main__":
    unittest.main()
