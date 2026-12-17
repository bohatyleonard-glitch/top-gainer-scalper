import unittest
from decimal import Decimal

from botko_engine.scanner import TopLiquidityScanner


class FakeOKX:
    def __init__(self, allowed, payload):
        self.allowed = frozenset(allowed)
        self.payload = payload
        self.ticker_calls = 0

    def get_account_allowed_usdc_spot_pairs(self):
        return self.allowed

    def get_spot_tickers(self):
        self.ticker_calls += 1
        return self.payload


class TopLiquidityScannerTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000_000

    def ticker(self, instrument, volume, *, ts=None, bid="1", ask="1.01"):
        return {
            "instId": instrument, "volCcy24h": str(volume), "last": "1",
            "bidPx": bid, "askPx": ask, "ts": str(self.now if ts is None else ts),
        }

    def test_ranks_only_account_enabled_usdc_pairs_by_quote_volume(self):
        client = FakeOKX(
            {"AAA-USDC", "BBB-USDC"},
            {"code": "0", "data": [
                self.ticker("AAA-USDC", "100"),
                self.ticker("BBB-USDC", "500"),
                self.ticker("CCC-USDC", "900"),
                self.ticker("AAA-USDT", "1000"),
            ]},
        )
        result = TopLiquidityScanner(client, min_quote_volume_usdc=Decimal("0"), now_ms=lambda: self.now).scan()
        self.assertEqual([row["instrument"] for row in result], ["BBB-USDC", "AAA-USDC"])
        self.assertEqual(result[0]["quote_volume_24h_usdc"], Decimal("500"))

    def test_excludes_stale_malformed_duplicate_and_crossed_tickers(self):
        client = FakeOKX(
            {"AAA-USDC", "BBB-USDC", "CCC-USDC", "DDD-USDC"},
            {"code": "0", "data": [
                self.ticker("AAA-USDC", "500", ts=self.now - 61_000),
                self.ticker("BBB-USDC", "bad"),
                self.ticker("CCC-USDC", "300", bid="2", ask="1"),
                self.ticker("DDD-USDC", "200"),
                self.ticker("DDD-USDC", "900"),
            ]},
        )
        result = TopLiquidityScanner(client, min_quote_volume_usdc=Decimal("0"), now_ms=lambda: self.now).scan()
        self.assertEqual([row["instrument"] for row in result], ["DDD-USDC"])

    def test_applies_minimum_quote_volume_and_top_n(self):
        client = FakeOKX(
            {"AAA-USDC", "BBB-USDC", "CCC-USDC"},
            {"code": "0", "data": [
                self.ticker("AAA-USDC", "100"),
                self.ticker("BBB-USDC", "200"),
                self.ticker("CCC-USDC", "300"),
            ]},
        )
        result = TopLiquidityScanner(
            client, limit=2, min_quote_volume_usdc=Decimal("150"),
            now_ms=lambda: self.now,
        ).scan()
        self.assertEqual([row["instrument"] for row in result], ["CCC-USDC", "BBB-USDC"])

    def test_excludes_pairs_with_excessive_bid_ask_spread(self):
        client = FakeOKX(
            {"AAA-USDC", "BBB-USDC"},
            {"code": "0", "data": [
                self.ticker("AAA-USDC", "500", bid="1", ask="1.005"),
                self.ticker("BBB-USDC", "900", bid="1", ask="1.05"),
            ]},
        )
        result = TopLiquidityScanner(
            client, min_quote_volume_usdc=Decimal("0"), max_spread_pct=Decimal("1.0"), now_ms=lambda: self.now,
        ).scan()
        self.assertEqual([row["instrument"] for row in result], ["AAA-USDC"])
        self.assertLessEqual(result[0]["spread_pct"], Decimal("1.0"))

    def test_apex_volume_threshold_exclusions_and_account_filtered_fallback(self):
        symbols = ["AAA-USDC", "BBB-USDC", "CCC-USDC", "DDD-USDC", "EEE-USDC", "FFF-USDC"]
        client = FakeOKX(
            set(symbols) | {"BTC-USDC"},
            {"code": "0", "data": [
                self.ticker("AAA-USDC", "100000"),
                self.ticker("BBB-USDC", "200000"),
                self.ticker("CCC-USDC", "300000"),
                self.ticker("DDD-USDC", "400000"),
                self.ticker("EEE-USDC", "450000"),
                self.ticker("BTC-USDC", "9000000"),
            ]},
        )
        result = TopLiquidityScanner(
            client, initial_symbols=symbols,
            excluded_symbols={"CCC-USDC", "BTC-USDC"},
            now_ms=lambda: self.now,
        ).scan()
        self.assertEqual(
            [row["instrument"] for row in result],
            ["AAA-USDC", "BBB-USDC", "DDD-USDC", "EEE-USDC"],
        )

    def test_apex_scanner_uses_volume_ranking_when_at_least_five_pairs_clear_threshold(self):
        symbols = [f"T{i}-USDC" for i in range(6)]
        client = FakeOKX(
            set(symbols),
            {"code": "0", "data": [
                self.ticker(symbols[0], "500000"),
                self.ticker(symbols[1], "900000"),
                self.ticker(symbols[2], "700000"),
                self.ticker(symbols[3], "800000"),
                self.ticker(symbols[4], "600000"),
                self.ticker(symbols[5], "100000"),
            ]},
        )
        result = TopLiquidityScanner(
            client, initial_symbols=symbols, now_ms=lambda: self.now,
        ).scan()
        self.assertEqual(
            [row["instrument"] for row in result],
            [symbols[1], symbols[3], symbols[2], symbols[4], symbols[0]],
        )

    def test_empty_allowlist_does_not_fetch_tickers(self):
        client = FakeOKX(set(), {"code": "0", "data": []})
        self.assertEqual(TopLiquidityScanner(client).scan(), [])
        self.assertEqual(client.ticker_calls, 0)

    def test_rejects_bad_exchange_response(self):
        client = FakeOKX({"AAA-USDC"}, {"code": "50000", "data": []})
        with self.assertRaises(ValueError):
            TopLiquidityScanner(client, now_ms=lambda: self.now).scan()


if __name__ == "__main__":
    unittest.main()
