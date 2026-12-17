import unittest
from unittest.mock import patch

from botko_engine.exchanges.okx_client import OKXClient, OKXError


class FakeHistoryClient:
    fetch_historical_candles = OKXClient.fetch_historical_candles

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_history_candles(self, instrument, *, bar, limit, after=None):
        self.calls.append((instrument, bar, limit, after))
        if not self.pages:
            return {"code": "0", "data": []}
        return self.pages.pop(0)


def candle(ts, confirm="1", *, open_price="10", high="12", low="9", close="11"):
    return [str(ts), open_price, high, low, close, "100", "1000", "1000", confirm]


class HistoricalCandleTests(unittest.TestCase):
    def test_paginates_backwards_and_returns_confirmed_rows_oldest_first(self):
        client = FakeHistoryClient([
            {"code": "0", "data": [candle(2700000), candle(1800000)]},
            {"code": "0", "data": [candle(900000), candle(1)]},
        ])
        with patch("botko_engine.exchanges.okx_client.time.sleep"):
            result = client.fetch_historical_candles(
                "AAA-USDC", bar="15m", since_ms=900000, until_ms=2700000,
                page_size=2, max_pages=5,
            )
        self.assertEqual([int(row[0]) for row in result], [900000, 1800000, 2700000])
        self.assertEqual(client.calls[0], ("AAA-USDC", "15m", 2, None))
        self.assertEqual(client.calls[1], ("AAA-USDC", "15m", 2, 1800000))

    def test_rejects_malformed_ohlc_in_historical_response(self):
        client = FakeHistoryClient([
            {"code": "0", "data": [candle(3000, high="8", low="9"), candle(1800000)]},
        ])
        with self.assertRaises(OKXError):
            client.fetch_historical_candles(
                "AAA-USDC", since_ms=900000, until_ms=2700000, page_size=2,
            )

    def test_fails_closed_when_requested_start_is_not_reached(self):
        client = FakeHistoryClient([
            {"code": "0", "data": [candle(2700000), candle(1800000)]},
        ])
        with patch("botko_engine.exchanges.okx_client.time.sleep"):
            with self.assertRaisesRegex(OKXError, "complete"):
                client.fetch_historical_candles(
                    "AAA-USDC", since_ms=900000, until_ms=2700000,
                    page_size=2, max_pages=1,
                )

    def test_excludes_unconfirmed_rows_from_backtest_history(self):
        client = FakeHistoryClient([
            {"code": "0", "data": [candle(2700000, "0"), candle(1800000)]},
            {"code": "0", "data": [candle(900000), candle(1)]},
        ])
        with patch("botko_engine.exchanges.okx_client.time.sleep"):
            result = client.fetch_historical_candles(
                "AAA-USDC", since_ms=900000, until_ms=2700000,
                page_size=2, max_pages=5,
            )
        self.assertEqual([int(row[0]) for row in result], [900000, 1800000])


if __name__ == "__main__":
    unittest.main()
