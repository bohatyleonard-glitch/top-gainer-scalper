import unittest
from decimal import Decimal

from botko_engine.market.top_movers import top_movers


def t(inst, last, open24, vol="1000000"):
    return {"instId": inst, "last": last, "open24h": open24, "volCcy24h": vol, "high24h": "1", "low24h": "1"}


class TopMoversTests(unittest.TestCase):
    def test_ranks_liquid_pairs_of_one_quote(self):
        rows = [t("AAA-USDC", "110", "100"), t("BBB-USDC", "95", "100"), t("CCC-USDC", "130", "100", vol="10"),
                t("DDD-USDT", "200", "100"), t("EURC-USDC", "1.2", "1"), t("EEE-USDC", "101", "100"),
                {"instId": "BAD-USDC", "last": "x"}]
        result = top_movers(rows, quote="USDC", limit=2, bot_pairs=["aaa-usdc"])
        self.assertEqual([g["instrument"] for g in result["gainers"]], ["AAA-USDC", "EEE-USDC"])
        self.assertEqual(result["gainers"][0]["change_24h_pct"], "10.00")
        self.assertTrue(result["gainers"][0]["in_bot"])
        self.assertEqual(result["losers"][0]["instrument"], "BBB-USDC")
        self.assertEqual(result["pairs_checked"], 3)          # CCC thin, DDD USDT, EURC stable, BAD invalid
        self.assertNotIn("_change", result["gainers"][0])

    def test_usdt_quote(self):
        result = top_movers([t("DDD-USDT", "200", "100")], quote="usdt")
        self.assertEqual(result["gainers"][0]["change_24h_pct"], "100.00")
