import unittest
from datetime import datetime
from decimal import Decimal

from botko_engine.trading.daily import TZ, daily_loss_limit, day_bounds_ms, day_stats, local_day, summary_text


def fill(ts, side, qty, price, order, trade, inst="SOL-USDC", fee="0"):
    return {"instrument": inst, "side": side, "quantity": qty, "price": price, "fee": fee, "fee_currency": "USDC",
            "timestamp_ms": int(ts * 1000), "order_id": order, "trade_id": trade,
            "base_currency": inst.split("-")[0], "quote_currency": "USDC", "net_base_qty": qty}


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.noon = datetime(2026, 12, 18, 12, 0, tzinfo=TZ).timestamp()
        self.yesterday = datetime(2026, 12, 17, 23, 30, tzinfo=TZ).timestamp()

    def test_local_day_and_bounds(self):
        self.assertEqual(local_day(self.noon), "2026-12-18")
        start, end = day_bounds_ms(self.noon)
        self.assertEqual(start, int(datetime(2026, 12, 18, tzinfo=TZ).timestamp() * 1000))
        self.assertEqual(end - start, 86_400_000)
        summer = datetime(2026, 3, 29, 12, tzinfo=TZ).timestamp()      # DST day has 23 hours
        start, end = day_bounds_ms(summer)
        self.assertEqual(end - start, 23 * 3_600_000)

    def test_day_stats_counts_only_todays_closed_orders(self):
        fills = [
            fill(self.yesterday - 60, "buy", "1", "100", "b0", "t0"),
            fill(self.yesterday, "sell", "1", "110", "s0", "t1"),                # yesterday's profit
            fill(self.noon - 600, "buy", "2", "100", "b1", "t2"),
            fill(self.noon - 300, "sell", "1", "97", "s1", "t3"),                # split SELL order
            fill(self.noon - 299, "sell", "1", "97", "s1", "t4"),
            fill(self.noon - 200, "buy", "1", "10", "b2", "t5", inst="ADA-USDC"),
            fill(self.noon - 100, "sell", "1", "12", "s2", "t6", inst="ADA-USDC"),
        ]
        stats = day_stats(fills, self.noon)
        self.assertEqual(stats["closed_trades"], 2)
        self.assertEqual(stats["realized_usdc"], Decimal("-4"))
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(stats["buys"], 2)
        self.assertEqual(stats["worst"]["instrument"], "SOL-USDC")
        self.assertEqual(stats["best"]["instrument"], "ADA-USDC")

    def test_daily_loss_limit(self):
        self.assertEqual(daily_loss_limit({"capital_usdc": "1000"}), Decimal("30.00"))
        self.assertEqual(daily_loss_limit({"capital_usdc": "5000", "max_daily_loss_pct": "2"}), Decimal("100.00"))
        self.assertEqual(daily_loss_limit({"capital_usdc": "5000", "max_daily_loss_pct": "0"}), Decimal("0"))
        self.assertEqual(daily_loss_limit({"capital_usdc": "x"}), Decimal("0"))

    def test_summary_text(self):
        stats = day_stats([], self.noon)
        text = summary_text(stats, open_positions=1, auto_on=True, strategy="RSI", limit_usdc=Decimal("30"),
                            blocked=False)
        self.assertIn("2026-12-18", text)
        self.assertIn("+0.00 USDC", text)
        self.assertIn("Denný limit straty: 30 USDC", text)
        self.assertNotIn("Najlepší", text)


if __name__ == "__main__":
    unittest.main()
